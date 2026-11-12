// Voice input that actually works in the desktop app.
//
// The Waypoint window is pywebview on Microsoft WebView2. WebView2 exposes
// webkitSpeechRecognition but its recognizer has no speech service behind it, so every mic
// button failed ("network" / "not-allowed"). This file installs a drop-in replacement with the
// same interface (start/stop/abort, continuous, interimResults, lang, onresult/onerror/onend)
// that records with MediaRecorder and transcribes on the Waypoint server with local
// faster-whisper (voice_transcribe.py). Existing callers in agent.js / companion.js /
// napkin_depth.js keep working unchanged because they read window.SpeechRecognition.
//
// Must load BEFORE those scripts: they capture window.SpeechRecognition at load time.
(function () {
  "use strict";
  const native = window.SpeechRecognition || window.webkitSpeechRecognition || null;
  const hasRecorder = !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);
  const inWebView2 = !!(window.chrome && window.chrome.webview);
  let forced = null;
  try { forced = localStorage.getItem("waypoint.voiceEngine"); } catch (_) {}
  // "native" lets a real browser (Chrome) keep Google's streaming recognizer if preferred.
  const useRecorder = hasRecorder && (forced === "local" || (forced !== "native" && (inWebView2 || !native)));
  window.WAYPOINT_VOICE_ENGINE = useRecorder ? "local" : (native ? "native" : "none");
  if (!useRecorder) return;

  const INTERIM_MS = 3500;

  function pickMime() {
    const options = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
    for (const m of options) {
      try { if (MediaRecorder.isTypeSupported(m)) return m; } catch (_) {}
    }
    return "";
  }

  function resultEvent(text, isFinal) {
    const alt = { transcript: text, confidence: isFinal ? 0.9 : 0.5 };
    const result = [alt];
    result.isFinal = isFinal;
    result.item = i => result[i];
    const results = [result];
    results.item = i => results[i];
    return { resultIndex: 0, results };
  }

  let warmed = false;
  function warm() {
    if (warmed) return;
    warmed = true;
    fetch("/api/voice/warm", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }).catch(() => {});
  }

  class RecorderRecognition {
    constructor() {
      this.continuous = false;
      this.interimResults = false;
      this.lang = "";
      this.onresult = null;
      this.onerror = null;
      this.onend = null;
      this.onstart = null;
      this.waypointRecorder = true;  // lets callers know results arrive after stop()
      this._stream = null;
      this._rec = null;
      this._chunks = [];
      this._timer = null;
      this._interimBusy = false;
      this._stopped = false;
      this._aborted = false;
      this._mime = "";
      warm();
    }

    _emit(name, payload) {
      const fn = this["on" + name];
      if (typeof fn === "function") {
        try { fn.call(this, payload); } catch (err) { console.error("[voice]", err); }
      }
    }

    _fail(code, message) {
      this._cleanup();
      this._emit("error", { error: code, message });
      this._emit("end", {});
    }

    _cleanup() {
      clearInterval(this._timer);
      this._timer = null;
      if (this._stream) {
        this._stream.getTracks().forEach(t => { try { t.stop(); } catch (_) {} });
        this._stream = null;
      }
    }

    _blob() {
      return new Blob(this._chunks, { type: this._mime || "audio/webm" });
    }

    async _transcribe(blob, quick) {
      const form = new FormData();
      const ext = (this._mime || "").includes("ogg") ? "ogg" : (this._mime || "").includes("mp4") ? "m4a" : "webm";
      form.append("audio", blob, `speech.${ext}`);
      form.append("lang", this.lang || document.documentElement.lang || "");
      if (quick) form.append("quick", "1");
      const res = await fetch("/api/voice/transcribe", { method: "POST", body: form });
      let body = {};
      try { body = await res.json(); } catch (_) {}
      if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
      return (body.text || "").trim();
    }

    async start() {
      if (this._rec) throw new DOMException("recognition already started", "InvalidStateError");
      this._stopped = false;
      this._aborted = false;
      this._chunks = [];
      try {
        this._stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
      } catch (err) {
        const denied = err && (err.name === "NotAllowedError" || err.name === "SecurityError");
        this._fail(denied ? "not-allowed" : "audio-capture", String(err && err.message || err));
        return;
      }
      this._mime = pickMime();
      try {
        this._rec = new MediaRecorder(this._stream, this._mime ? { mimeType: this._mime } : undefined);
      } catch (err) {
        this._fail("audio-capture", String(err && err.message || err));
        return;
      }
      this._rec.ondataavailable = ev => { if (ev.data && ev.data.size) this._chunks.push(ev.data); };
      this._rec.onstop = () => this._finish();
      this._rec.start(1000);
      this._emit("start", {});
      if (this.interimResults) {
        this._timer = setInterval(() => this._interim(), INTERIM_MS);
      }
    }

    async _interim() {
      if (this._interimBusy || this._stopped || !this._chunks.length) return;
      this._interimBusy = true;
      try {
        const text = await this._transcribe(this._blob(), true);
        if (text && !this._stopped) this._emit("result", resultEvent(text, false));
      } catch (_) {
        // previews are best-effort
      } finally {
        this._interimBusy = false;
      }
    }

    async _finish() {
      this._cleanup();
      const rec = this._rec;
      this._rec = null;
      if (this._aborted) { this._emit("end", {}); return; }
      if (!this._chunks.length) { this._emit("end", {}); return; }
      try {
        const text = await this._transcribe(this._blob(), false);
        if (text) this._emit("result", resultEvent(text, true));
        else this._emit("error", { error: "no-speech", message: "No speech detected" });
      } catch (err) {
        this._emit("error", { error: "network", message: String(err && err.message || err) });
      }
      this._emit("end", {});
      void rec;
    }

    stop() {
      this._stopped = true;
      clearInterval(this._timer);
      if (this._rec && this._rec.state !== "inactive") {
        try { this._rec.stop(); } catch (_) { this._finish(); }
      } else if (!this._rec) {
        this._cleanup();
      }
    }

    abort() {
      this._aborted = true;
      this.stop();
    }
  }

  // "Transcribing…" cue between pressing stop and the final text arriving.
  const style = document.createElement("style");
  style.textContent = `
    .agc-mic-busy, .companion-mic-busy { animation: wp-voice-busy 0.9s ease-in-out infinite; }
    @keyframes wp-voice-busy { 50% { opacity: 0.35; } }
    @media (prefers-reduced-motion: reduce) { .agc-mic-busy, .companion-mic-busy { animation: none; opacity: 0.6; } }`;
  (document.head || document.documentElement).appendChild(style);

  window.WaypointRecorderRecognition = RecorderRecognition;
  window.SpeechRecognition = RecorderRecognition;
  window.webkitSpeechRecognition = RecorderRecognition;
})();
