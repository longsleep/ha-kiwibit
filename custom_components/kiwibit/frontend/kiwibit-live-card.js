// Kiwibit live card: still image, a tap starts the live view.
// Unlike the stock camera player it sends "startLive" on the WebRTC data channel, the command
// the camera is known to wait for before it sends pictures.
// Signaling runs through Home Assistant's own camera/webrtc/* websocket commands.

const TEXT = {
  en: {
    start: "Start live view", stop: "Stop", waking: "Waking the camera…", connecting: "Connecting…",
    failed: "Live view failed:", ended: "Live view ended", no_entity: "Camera not found:",
    lost: "connection lost", no_video: "connected, but no picture (does this browser support H.265?)",
    offline: "The feeder is offline",
    card_name: "Kiwibit: live view", card_desc: "Still image of the feeder; tap to start the live view.",
  },
  de: {
    start: "Live-Bild starten", stop: "Beenden", waking: "Kamera wird geweckt…", connecting: "Verbinde…",
    failed: "Live-Bild fehlgeschlagen:", ended: "Live-Bild beendet", no_entity: "Kamera nicht gefunden:",
    lost: "Verbindung verloren", no_video: "verbunden, aber kein Bild (unterstützt dieser Browser H.265?)",
    offline: "Der Feeder ist offline",
    card_name: "Kiwibit: Live-Bild", card_desc: "Standbild des Feeders, Antippen startet das Live-Bild.",
  },
};
const NO_VIDEO_MS = 20000;
// Automatic mode (auto: false turns it off): a few seconds of live view now and then for a fresh picture.
// Never longer: according to Kiwibit the camera records nothing during a live view, so no visits would be counted.
const LIVE_MS = 285000; // just under the limit in Home Assistant (LIVE_MAX_S)
const BRIEF_MS = 4000;
const TICK_MS = 10000;
const MIN_BATTERY = 15;

class KiwibitLiveCard extends HTMLElement {
  setConfig(config) {
    if (!config || !config.camera) throw new Error("camera is required");
    this._config = { resolution: "1280x720", auto: true, refresh_minutes: 5, ...config };
    this._build();
  }

  set hass(hass) {
    this._hass = hass;
    this._poster();
    if (!this._nextAuto) this._tick();
  }

  connectedCallback() {
    this._nextAuto = 0;
    this._onVisible = () => (document.visibilityState === "visible" ? this._tick() : this._config?.auto && this._stop());
    document.addEventListener("visibilitychange", this._onVisible);
    this._ticker = setInterval(() => this._tick(), TICK_MS);
    this._tick();
  }

  // Automatic mode. Nothing happens while nobody looks, the feeder is offline or its battery is low.
  _tick() {
    if (!this._config?.auto || !this._hass || !this.isConnected || this._pc || this._busy) return;
    if (document.visibilityState !== "visible" || !this._hass.connection.connected) return;
    const a = this._hass.states[this._config.camera]?.attributes;
    if (!a || a.online === false || (a.battery_level ?? 100) < MIN_BATTERY || Date.now() < this._nextAuto) return;
    const every = Math.max(1, Number(this._config.refresh_minutes) || 5) * 60000;
    const age = Date.now() - (Date.parse(a.image_time) || 0);
    if (age < every) return; // still fresh, maybe thanks to another screen or a recording
    this._nextAuto = Date.now() + every;
    this._start(true);
  }

  static getStubConfig(hass) {
    const id = Object.keys(hass.states).find((e) => e.startsWith("camera.") && hass.entities?.[e]?.platform === "kiwibit");
    return { camera: id || "" };
  }

  getCardSize() {
    return 5;
  }

  disconnectedCallback() {
    clearInterval(this._ticker);
    document.removeEventListener("visibilitychange", this._onVisible);
    this._stop(); // leaving the dashboard must let the battery camera sleep again
  }

  _t(key) {
    const lang = String(this._hass?.locale?.language || this._hass?.language || "en").split("-")[0];
    return (TEXT[lang] || TEXT.en)[key];
  }

  _build() {
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this.shadowRoot.innerHTML = `
      <style>
        ha-card { overflow: hidden; }
        .box { position: relative; aspect-ratio: 16 / 9; background: #000; }
        img, video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; }
        [hidden] { display: none !important; }
        button { position: absolute; border: 0; cursor: pointer; color: #fff; background: rgba(0, 0, 0, .55);
          font: inherit; border-radius: 20px; padding: 10px 18px; }
        .start, .stop { left: 8px; top: 8px; padding: 3px 10px; border-radius: 12px; font-size: 13px; line-height: 18px; }
        .time { position: absolute; right: 10px; top: 10px; padding: 3px 9px; border-radius: 12px; color: #fff;
          background: rgba(0, 0, 0, .55); font-size: 13px; }
        .msg { position: absolute; left: 0; right: 0; bottom: 0; padding: 8px 12px; color: #fff;
          background: rgba(0, 0, 0, .55); font-size: 14px; }
      </style>
      <ha-card><div class="box">
        <img alt="" hidden><video autoplay playsinline muted controls hidden></video>
        <button class="start"></button><button class="stop" hidden></button>
        <div class="time" hidden></div><div class="msg" role="status" hidden></div>
      </div></ha-card>`;
    const $ = (s) => this.shadowRoot.querySelector(s);
    this._img = $("img");
    this._video = $("video");
    this._startBtn = $(".start");
    this._stopBtn = $(".stop");
    this._msgEl = $(".msg");
    this._timeEl = $(".time");
    this._startBtn.addEventListener("click", () => this._start());
    this._stopBtn.addEventListener("click", () => this._stop());
    this._video.addEventListener("playing", () => this._playing());
  }

  _poster() {
    if (!this._img || !this._hass) return;
    this._startBtn.textContent = "▶ Live";
    this._startBtn.title = this._t("start");
    this._startBtn.setAttribute("aria-label", this._t("start"));
    this._stopBtn.textContent = this._t("stop");
    const state = this._hass.states[this._config.camera];
    if (!state) {
      this._message(`${this._t("no_entity")} ${this._config.camera}`);
      this._missing = true;
      return;
    }
    if (this._missing) {
      // Home Assistant was still starting: the camera is there now.
      this._missing = false;
      this._message("");
    }
    const offline = state.attributes.online === false;
    if (offline !== Boolean(this._offline) && !this._pc && !this._busy) {
      this._offline = offline;
      this._message(offline ? this._t("offline") : "");
    }
    const pic = state.attributes.entity_picture;
    const time = state.attributes.image_time;
    // The picture URL stays the same when the picture changes, so its time is part of the key.
    const key = `${pic}|${time}`;
    if (pic && key !== this._picKey) {
      this._picKey = key;
      this._pic = `${pic}${pic.includes("?") ? "&" : "?"}t=${encodeURIComponent(time || "")}`;
      this._img.src = this._pic;
      this._img.hidden = Boolean(this._pc);
    }
    const when = time ? new Date(time) : null;
    this._timeEl.textContent = when
      ? when.toLocaleString(this._locale(), {
        day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", ...this._clock(),
      }) : "";
    this._timeEl.hidden = !when || Boolean(this._pc);
  }

  // Language plus the country of this Home Assistant ("en-DE"): 24 hours and day before month in Europe.
  _locale() {
    const lang = this._hass?.locale?.language || this._hass?.language || "en";
    const country = this._hass?.config?.country;
    return country && !lang.includes("-") ? `${lang}-${country}` : lang;
  }

  // The time format chosen in the user's profile wins.
  _clock() {
    const format = this._hass?.locale?.time_format;
    return format === "24" ? { hourCycle: "h23" } : format === "12" ? { hourCycle: "h12" } : {};
  }

  _message(text) {
    this._msgEl.textContent = text || "";
    this._msgEl.hidden = !text;
  }

  _playing() {
    if (!this._pc) return;
    clearTimeout(this._noVideo);
    this._img.hidden = true;
    this._message("");
    clearTimeout(this._stillTimer);
    this._stillTimer = setTimeout(() => {
      this._keepStill();
      this._stillTimer = setInterval(() => this._keepStill(), 60000);
    }, 3000);
    clearTimeout(this._endTimer);
    this._endTimer = setTimeout(() => this._stop(), this._brief ? BRIEF_MS : LIVE_MS);
  }

  // The cloud only has pictures of recordings: keep a live frame as the camera's newest still image.
  _keepStill() {
    const v = this._video;
    if (!this._pc || !v || !v.videoWidth || v.readyState < 2 || !this._hass.connection.connected) return;
    const canvas = document.createElement("canvas");
    canvas.width = v.videoWidth;
    canvas.height = v.videoHeight;
    canvas.getContext("2d").drawImage(v, 0, 0);
    const image = canvas.toDataURL("image/jpeg", 0.88).split(",")[1];
    this._hass.connection.sendMessagePromise({ type: "kiwibit/live_still", entity_id: this._config.camera, image })
      .catch((err) => console.warn("kiwibit: live frame not saved", err));
  }

  async _start(brief = false) {
    if (this._pc || this._busy || !this._hass) return;
    this._busy = true;
    this._brief = brief;
    const entity_id = this._config.camera;
    const conn = this._hass.connection;
    const run = (this._run = (this._run || 0) + 1);
    const current = () => run === this._run;
    // Home Assistant restarted or the network dropped: an old offer cannot be reused.
    this._conn = conn;
    this._onLost = () => current() && this._stop();
    conn.addEventListener("disconnected", this._onLost);
    this._startBtn.hidden = true;
    this._timeEl.hidden = true;
    this._stopBtn.hidden = false;
    this._message(this._t("waking"));
    try {
      const client = await conn.sendMessagePromise({ type: "camera/webrtc/get_client_config", entity_id });
      if (!current()) return;
      const pc = (this._pc = new RTCPeerConnection(client.configuration));
      const channel = pc.createDataChannel(client.dataChannel || "dataChannel");
      channel.onopen = () => this._startLive(channel);
      // sendrecv without a track: nothing is sent, but the camera only answers such an offer.
      pc.addTransceiver("audio", { direction: "sendrecv" });
      pc.addTransceiver("video", { direction: "recvonly" });
      const stream = new MediaStream();
      pc.ontrack = (ev) => {
        stream.addTrack(ev.track);
        this._video.srcObject = stream;
        this._video.hidden = false;
        this._video.play().catch(() => {});
      };
      pc.onconnectionstatechange = () => {
        if (!current()) return;
        if (pc.connectionState === "failed") this._fail(this._t("lost"));
        if (pc.connectionState === "connected") {
          this._message(this._t("connecting"));
          this._noVideo = setTimeout(() => current() && this._fail(this._t("no_video")), NO_VIDEO_MS);
        }
      };
      let session = null;
      const waiting = [];
      const send = (candidate) =>
        conn.sendMessagePromise({ type: "camera/webrtc/candidate", entity_id, session_id: session, candidate }).catch(() => {});
      pc.onicecandidate = (ev) => {
        if (!ev.candidate || !ev.candidate.candidate) return;
        const c = ev.candidate.toJSON();
        if (session) send(c);
        else waiting.push(c);
      };
      const remote = [];
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      if (!current()) return;
      const unsub = await conn.subscribeMessage(async (msg) => {
        if (!current()) return;
        try {
          if (msg.type === "session") {
            session = msg.session_id;
            waiting.splice(0).forEach(send);
          } else if (msg.type === "answer") {
            await pc.setRemoteDescription({ type: "answer", sdp: msg.answer });
            for (const c of remote.splice(0)) await pc.addIceCandidate(c);
          } else if (msg.type === "candidate") {
            if (pc.remoteDescription) await pc.addIceCandidate(msg.candidate);
            else remote.push(msg.candidate);
          } else if (msg.type === "error") {
            this._fail(msg.message || msg.code);
          }
        } catch (err) {
          this._fail(err.message || String(err));
        }
      }, { type: "camera/webrtc/offer", entity_id, offer: offer.sdp }, { resubscribe: false });
      if (current()) this._unsub = unsub;
      else unsub();
    } catch (err) {
      if (current()) this._fail(err.message || err.code || String(err));
    }
  }

  _startLive(channel) {
    const now = String(Date.now());
    const resolution = this._config.resolution;
    const large = resolution === "1920x1080" || resolution === "3840x2160";
    channel.send(JSON.stringify({
      action: "startLive", requestID: now, connectionID: "", timeStamp: now,
      size: large ? "1920x1080" : "medium", resolution,
    }));
  }

  _fail(reason) {
    this._stop();
    this._message(`${this._t("failed")} ${reason}`);
  }

  _stop() {
    this._run = (this._run || 0) + 1;
    clearTimeout(this._noVideo);
    clearTimeout(this._stillTimer);
    clearTimeout(this._endTimer);
    this._busy = false;
    if (this._onLost) this._conn.removeEventListener("disconnected", this._onLost);
    this._onLost = null;
    this._keepStill();
    if (this._unsub) {
      Promise.resolve(this._unsub()).catch(() => {});
      this._unsub = null;
    }
    if (this._pc) {
      this._pc.close();
      this._pc = null;
    }
    if (!this._video) return;
    this._video.srcObject = null;
    this._video.hidden = true;
    this._img.hidden = !this._pic;
    this._timeEl.hidden = !this._timeEl.textContent;
    this._startBtn.hidden = false;
    this._stopBtn.hidden = true;
    this._message("");
  }
}

// While it starts, Home Assistant replaces window.customElements. A card defined before that is unknown
// afterwards ("Custom element doesn't exist"), so wait for Home Assistant's own element. The timeout is
// for pages without it.
function register() {
  if (!customElements.get("kiwibit-live-card")) customElements.define("kiwibit-live-card", KiwibitLiveCard);
}
customElements.whenDefined("home-assistant").then(register);
setTimeout(register, 10000);

if (!(window.customCards || []).some((c) => c.type === "kiwibit-live-card")) {
  const lang = String(navigator.language || "en").split("-")[0];
  const t = TEXT[lang] || TEXT.en;
  window.customCards = window.customCards || [];
  window.customCards.push({ type: "kiwibit-live-card", name: t.card_name, description: t.card_desc, preview: false });
}
