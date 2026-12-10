"use strict";

// ---- tuning ---------------------------------------------------------------
const POLL_MS = 1000;          // how often the page asks the local server for state
const TICK_MS = 250;           // progress bar and lyric highlight refresh
// Paused this long: switch to the big clock. "?idle=5" in the address overrides it for testing.
const IDLE_AFTER_S = Number(new URLSearchParams(location.search).get("idle")) || 300;
const WAKE_MS = 30000;         // tapping the idle clock shows the player this long
const LYRIC_LEAD_MS = 200;     // highlight a line slightly before it is sung
const SHIFT_EVERY_MS = 120000; // burn-in protection: move the layout a little
const SHIFT_MAX_VH = 0.6;
const TEXT_SWAP_MS = 200;      // title and lyrics fade out this long before changing
const LOADING_AFTER_MS = 600;  // show the lyrics placeholder if the lookup takes longer
const VOLUME_PER_STEP = 2;     // percent of volume per dial step
const VOLUME_SEND_MS = 200;    // send volume to Spotify at most this often
const VOLUME_SHOW_MS = 1500;   // how long the volume bar stays visible
const CHAT_CLOSE_MS = 10000;   // the chat window closes this long after a spoken conversation ends
const CHAT_MISS_MS = 3000;     // ...or this soon if it opened and nothing was said
const CHAT_TOUCH_MS = 30000;   // ...or this long after the last tap or key press in it
const BG_IDLE_MS = 300000;     // on the idle clock, change the background photo this often
const UPNEXT_FETCH_MS = 25000; // ask what plays next when this much of the song is left
const UPNEXT_SHOW_MS = 15000;  // show the "up next" bubble when this much of the song is left...
const UPNEXT_FOR_MS = 5000;    // ...and take it away again after this long
const VOLUME_HOLD_MS = 3000;   // ignore Spotify's reported volume this long after a turn

const $ = (id) => document.getElementById(id);
const el = {
  artA: $("art-a"), artB: $("art-b"), meta: $("meta"), title: $("title"), artist: $("artist"),
  bar: $("bar"), fill: $("bar-fill"), elapsed: $("elapsed"), remaining: $("remaining"),
  lyrics: $("lyrics"), lines: $("lyrics-lines"), plain: $("lyrics-plain"), msg: $("lyrics-msg"),
  clock: $("clock-small"), status: $("status"),
  idleTime: $("idle-time"), idleDate: $("idle-date"), idleNote: $("idle-note"),
  timerChip: $("timer-chip"),
  vol: $("volume"), volFill: $("volume-fill"), volText: $("volume-text"),
  setupText: $("setup-text"), login: $("btn-login"), toast: $("toast"),
};

let st = null;            // last state from the server
let stGotAt = 0;          // performance.now() when the last state arrived
let stAt = 0;             // performance.now() at which st.progress_ms was true
let serverDown = false;
let trackId = null;
let lyrics = null;        // {status, lines?, text?}
let lineEls = [];
let activeLine = -2;
let wakeUntil = 0;
let toastTimer = 0;

// ---- helpers --------------------------------------------------------------

function fmt(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
}

function position() {
  if (!st || !st.track) return 0;
  let p = st.progress_ms;
  if (st.is_playing) p += performance.now() - stAt;
  return Math.min(Math.max(0, p), st.track.duration_ms || 0);
}

function toast(text) {
  el.toast.textContent = text;
  el.toast.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.toast.classList.remove("show"), 3500);
}

// Show or hide something that is switched by a class on <body>, with a closing animation:
// while it closes, "<name>-closing" is set for `ms` so the styles can play it out.
const closers = {};
function setShown(name, on, ms) {
  const body = document.body.classList;
  if (on) {
    clearTimeout(closers[name]);
    body.remove(name + "-closing");
    body.add(name);
  } else if (body.contains(name)) {
    body.remove(name);
    body.add(name + "-closing");
    clearTimeout(closers[name]);
    closers[name] = setTimeout(() => body.remove(name + "-closing"), ms);
  }
}

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

// ---- server ---------------------------------------------------------------

async function poll() {
  try {
    const r = await fetch("/api/state", { cache: "no-store" });
    const s = await r.json();
    st = s;
    stAt = performance.now() - (s.age_ms || 0);
    stGotAt = performance.now();
    if (s.volume != null && performance.now() - volTouched > VOLUME_HOLD_MS) vol = s.volume;
    if (s.voice) voice.state = s.voice.state;
    serverDown = false;
  } catch (e) {
    serverDown = true;
  }
  render();
}

async function control(action, value) {
  // Update the screen first, then tell the server.
  if (st && action === "toggle") {
    st.progress_ms = position();
    stAt = performance.now();
    st.is_playing = !st.is_playing;
    if (st.is_playing) st.paused_for_s = 0;
    render();
  } else if (st && action === "next" && st.track) {
    anticipateSkip();
  } else if (st && action === "seek") {
    st.progress_ms = value;
    stAt = performance.now();
    tick();
  }
  try {
    const r = await fetch("/api/control", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action, value }),
    });
    const res = await r.json();
    if (!res.ok) toast(res.error || "That did not work.");
  } catch (e) {
    toast("Player service not reachable.");
  }
  poll();
}

// ---- lyrics ---------------------------------------------------------------

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

async function loadLyrics(id) {
  // The old lyrics fade out while the new ones are fetched, then the new ones fade in.
  lyrics = { status: "loading" };
  el.lyrics.classList.add("fade");
  const slow = setTimeout(() => { if (trackId === id) el.lyrics.classList.add("loading"); }, LOADING_AFTER_MS);
  let result;
  try {
    const [r] = await Promise.all([
      fetch("/api/lyrics?id=" + encodeURIComponent(id), { cache: "no-store" }),
      sleep(TEXT_SWAP_MS + 50),
    ]);
    result = await r.json();
  } catch (e) {
    result = { status: "error" };
  }
  if (trackId !== id) { clearTimeout(slow); return; } // the track changed while we waited
  if (result.status === "stale") {
    setTimeout(() => { clearTimeout(slow); if (trackId === id) loadLyrics(id); }, 1500);
    return;
  }
  clearTimeout(slow);
  lyrics = result;
  renderLyrics();
  el.lyrics.classList.remove("loading");
  requestAnimationFrame(() => { if (trackId === id) el.lyrics.classList.remove("fade"); });
  if (result.status === "error") {
    setTimeout(() => { if (trackId === id && lyrics.status === "error") loadLyrics(id); }, 30000);
  }
}

function renderLyrics() {
  const messages = {
    loading: "",
    instrumental: "Instrumental",
    not_found: "No lyrics for this track",
    error: "Lyrics unavailable right now",
  };
  lineEls = [];
  activeLine = -2;
  el.lines.textContent = "";
  el.plain.textContent = "";
  const s = lyrics ? lyrics.status : "loading";
  if (s === "synced") {
    const frag = document.createDocumentFragment();
    lyrics.lines.forEach((line, i) => {
      const d = document.createElement("div");
      d.className = "line";
      d.textContent = line.text || "♪";
      d.dataset.i = i;
      frag.appendChild(d);
      lineEls.push(d);
    });
    el.lines.appendChild(frag);
    el.lyrics.dataset.state = "synced";
    el.lines.style.transition = "none"; // new lyrics appear in place instead of sliding in
    updateLine(true);
    void el.lines.offsetHeight;
    el.lines.style.transition = "";
  } else if (s === "plain") {
    el.plain.textContent = lyrics.text;
    el.plain.scrollTop = 0;
    el.lyrics.dataset.state = "plain";
  } else {
    el.msg.textContent = messages[s] || "";
    el.lyrics.dataset.state = "msg";
  }
}

function updateLine(force) {
  if (!lyrics || lyrics.status !== "synced" || !lineEls.length) return;
  const t = position() + LYRIC_LEAD_MS;
  const lines = lyrics.lines;
  let idx = -1;
  for (let i = 0; i < lines.length && lines[i].t <= t; i++) idx = i;
  if (idx === activeLine && !force) return;
  activeLine = idx;
  lineEls.forEach((d, i) => {
    d.classList.toggle("active", i === idx);
    d.classList.toggle("past", i < idx);
  });
  // Keep the current line (or the first one, before the song starts) centered.
  const target = lineEls[Math.max(idx, 0)];
  const y = el.lyrics.clientHeight / 2 - (target.offsetTop + target.offsetHeight / 2);
  el.lines.style.transform = "translateY(" + Math.round(y) + "px)";
}

// ---- dial and volume ------------------------------------------------------

let vol = null;          // volume shown on screen, 0-100
let volTouched = 0;      // performance.now() of the last dial turn
let volSentAt = 0;
let volSendTimer = 0;
let volHideTimer = 0;
let volWarned = 0;

function showVolume() {
  el.volFill.style.transform = "scaleY(" + (vol / 100).toFixed(3) + ")";
  setText(el.volText, String(vol));
  el.vol.classList.add("show");
  clearTimeout(volHideTimer);
  volHideTimer = setTimeout(() => el.vol.classList.remove("show"), VOLUME_SHOW_MS);
}

function sendVolume() {
  volSendTimer = 0;
  volSentAt = performance.now();
  fetch("/api/control", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ action: "volume", value: vol }),
  }).then((r) => r.json()).then((res) => {
    if (!res.ok) toast(res.error || "Volume change failed.");
  }).catch(() => toast("Player service not reachable."));
}

function turnDial(steps) {
  if (!st || !st.active) return;
  if (!st.supports_volume) {
    if (performance.now() - volWarned > 5000) toast("This Spotify device does not allow volume control.");
    volWarned = performance.now();
    return;
  }
  if (vol === null) vol = st.volume == null ? 50 : st.volume;
  vol = Math.min(100, Math.max(0, vol + steps * VOLUME_PER_STEP));
  volTouched = performance.now();
  showVolume(); // the screen updates now; Spotify follows, rate-limited
  if (!volSendTimer) {
    const wait = Math.max(0, VOLUME_SEND_MS - (performance.now() - volSentAt));
    volSendTimer = setTimeout(sendVolume, wait);
  }
}

function handleDial(ev) {
  if (ev.type === "level") document.body.style.setProperty("--lvl", ev.v); // loudness of her speech
  else if (ev.type === "voice") handleVoice(ev);
  else if (ev.type === "notice") poll();
  else if (ev.type === "turn") turnDial(ev.steps || 0);
  else if (ev.type === "press") control("toggle");
  else if (ev.type === "double") control("next");
  else if (ev.type === "long") openAssistant(!as.open);
}

function connectEvents() {
  const es = new EventSource("/api/events");
  es.onmessage = (m) => { try { handleDial(JSON.parse(m.data)); } catch (e) { /* ignore */ } };
  es.onerror = () => { es.close(); setTimeout(connectEvents, 3000); };
}

// ---- track change ---------------------------------------------------------

let artFront = el.artA;
let artUrl = null;
let artToken = 0;
let skipTimer = 0;

function hideArt() {
  el.artA.classList.remove("show");
  el.artB.classList.remove("show");
}

function setArt(url) {
  if (url === artUrl) return;
  artUrl = url;
  const token = ++artToken;
  if (!url) { hideArt(); return; }
  const prev = artFront;
  const next = prev === el.artA ? el.artB : el.artA;
  const pre = new Image(); // load first, so the fade starts with the picture ready
  pre.onload = () => {
    if (token !== artToken) return;
    if (next.classList.contains("show")) { // still mid-fade from a quick earlier skip
      next.style.transition = "none";
      next.classList.remove("show");
      void next.offsetWidth;
      next.style.transition = "";
    }
    next.src = url;
    next.style.zIndex = 2;
    prev.style.zIndex = 1;
    next.classList.add("show");
    artFront = next;
    setTimeout(() => { if (token === artToken) prev.classList.remove("show"); }, 600);
  };
  pre.onerror = () => { if (token === artToken) hideArt(); };
  pre.src = url;
}

// ---- background photos ------------------------------------------------------
// The photos in the backgrounds/ folder, in a shuffled order: a new one with every song,
// and every few minutes on the idle clock.

const bg = { images: [], order: [], at: -1, token: 0, changedAt: 0 };

async function loadBackgrounds() {
  try {
    const r = await fetch("/api/backgrounds", { cache: "no-store" });
    bg.images = (await r.json()).images || [];
  } catch (e) { bg.images = []; }
  document.body.classList.toggle("has-bg", bg.images.length > 0);
  if (bg.images.length) nextBackground();
}

function nextBackground() {
  if (!bg.images.length) return;
  bg.at += 1;
  if (bg.at >= bg.order.length) { // reshuffle, without showing the same photo twice in a row
    const last = bg.order[bg.order.length - 1];
    bg.order = bg.images.slice().sort(() => Math.random() - 0.5);
    if (bg.order.length > 1 && bg.order[0] === last) bg.order.push(bg.order.shift());
    bg.at = 0;
  }
  const url = bg.order[bg.at];
  const token = ++bg.token;
  bg.changedAt = performance.now();
  const pre = new Image(); // load first, so the fade starts with the picture ready
  pre.onload = () => {
    if (token !== bg.token) return;
    document.querySelectorAll(".bg").forEach((box) => {
      const [a, b] = box.children;
      const next = a.classList.contains("show") ? b : a;
      const prev = next === a ? b : a;
      next.style.backgroundImage = "url('" + url + "')";
      next.classList.add("show");
      prev.classList.remove("show");
    });
  };
  pre.src = url;
}

const SOURCE_WORDS = { playlist: "From playlist", album: "From album", artist: "From artist", liked: "From" };

function renderSource() {
  const src = st && st.track ? st.source : null;
  const box = $("source");
  box.classList.toggle("none", !src);
  if (!src) return; // keep the old text while it fades out
  setText($("source-kind"), SOURCE_WORDS[src.kind] || "From");
  setText($("source-name"), src.name);
  const img = $("source-img");
  img.classList.toggle("none", !src.image);
  if (src.image && img.getAttribute("src") !== src.image) img.src = src.image;
}

function swapTrack(track, first) {
  clearTimeout(skipTimer);
  setArt(track.art);
  if (!first) nextBackground();
  if (first) {
    setText(el.title, track.title);
    setText(el.artist, track.artist);
  } else {
    el.meta.classList.add("swap");
    setTimeout(() => {
      if (trackId !== track.id) return;
      setText(el.title, track.title);
      setText(el.artist, track.artist);
      el.meta.classList.remove("swap");
    }, TEXT_SWAP_MS);
  }
  loadLyrics(track.id);
}

// Called when "next" is pressed: start fading right away instead of waiting for Spotify.
function anticipateSkip() {
  const id = trackId;
  el.meta.classList.add("swap");
  el.lyrics.classList.add("fade");
  clearTimeout(skipTimer);
  skipTimer = setTimeout(() => { // the track never changed: bring everything back
    if (trackId !== id) return;
    el.meta.classList.remove("swap");
    if (lyrics && lyrics.status !== "loading") el.lyrics.classList.remove("fade");
  }, 4000);
}

// ---- assistant ------------------------------------------------------------

const KEYS = {
  abc: ["qwertyuiop", "asdfghjkl", "^zxcvbnm<", "#  >"],
  num: ["1234567890", "-/:;()$&@\"", ".,?!'<", "#  >"],
};
// log: the conversation as the server keeps it (typed and spoken turns). pending: a typed
// message that is on its way. kb: whether the on-screen keyboard is showing.
const as = { open: false, text: "", busy: false, shift: false, layer: "abc", log: [],
             kb: false, pending: null, pendingAfter: 0, drawn: "", shown: 0, draft: null };
let chatCloseTimer = null;

function renderKeyboard() {
  const kb = $("kb");
  kb.textContent = "";
  KEYS[as.layer].forEach((row, r) => {
    const div = document.createElement("div");
    div.className = "kb-row";
    const keys = r === 3 ? ["#", " ", ">"] : row.split("");
    keys.forEach((k) => {
      const b = document.createElement("button");
      b.className = "key";
      b.dataset.k = k;
      if (k === "^") { b.textContent = "shift"; b.classList.add("wide"); b.classList.toggle("on", as.shift); }
      else if (k === "<") { b.textContent = "delete"; b.classList.add("wide"); }
      else if (k === "#") { b.textContent = as.layer === "abc" ? "123" : "abc"; b.classList.add("wide"); }
      else if (k === " ") { b.textContent = "space"; b.classList.add("wide", "space"); }
      else if (k === ">") { b.textContent = "send"; b.classList.add("wide", "send"); }
      else b.textContent = as.shift ? k.toUpperCase() : k;
      div.appendChild(b);
    });
    kb.appendChild(div);
  });
}

function renderAssistant() {
  setShown("assistant-open", as.open, 220);
  if (as.open) document.body.classList.toggle("kb-open", as.kb); // unchanged while it closes
  setText($("as-text"), as.text);
  setText($("as-state"), voiceLabel());
  const list = as.log.slice();
  if (as.pending && !list.some((m) => m.n > as.pendingAfter)) list.push({ kind: "user", text: as.pending });
  if (voice.state === "listening") list.push({ kind: "user as-busy", text: "…" });
  else if (as.busy || voice.state === "thinking") {
    if (list.length && list[list.length - 1].kind === "user") list.push({ kind: "reply as-busy", text: "…" });
    else list.push({ kind: "user as-busy", text: "…" });
  }
  const key = JSON.stringify([list, as.draft]);
  if (key === as.drawn) return; // unchanged: leave the scroll position alone
  as.drawn = key;
  const log = $("as-log");
  log.textContent = "";
  list.forEach((m, i) => {
    const d = document.createElement("div");
    d.className = "as-msg as-" + m.kind + (i >= as.shown ? " as-new" : ""); // only new bubbles animate in
    d.textContent = m.text;
    if (m.kind === "email" && m.draft === as.draft) { // the draft still waiting for an answer
      const row = document.createElement("div");
      row.className = "as-email-row";
      [["Send", true], ["Cancel", false]].forEach(([label, send]) => {
        const b = document.createElement("button");
        b.textContent = label;
        b.className = send ? "send" : "";
        b.addEventListener("click", () => emailTap(send));
        row.appendChild(b);
      });
      d.appendChild(row);
    }
    log.appendChild(d);
  });
  as.shown = list.length;
  log.scrollTop = log.scrollHeight;
  requestAnimationFrame(() => { log.scrollTop = log.scrollHeight; }); // again once it is laid out
}

async function loadChat() {
  try {
    const r = await fetch("/api/chat", { cache: "no-store" });
    const chat = await r.json();
    as.log = chat.log || [];
    as.draft = chat.draft || null;
  } catch (e) { /* keep what is shown */ }
  renderAssistant();
}

// Send or Cancel on the email draft in the chat.
async function emailTap(send) {
  as.draft = null; // the buttons go at once, so it cannot be sent twice
  renderAssistant();
  try {
    await fetch("/api/email", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ send }),
    });
  } catch (e) { toast("Could not reach the player."); }
  loadChat();
}

function voiceLive() {
  return voice.state === "listening" || voice.state === "thinking" || voice.state === "speaking";
}

function openAssistant(open, byVoice) {
  if (open && !(st && st.assistant)) { toast("The assistant is not set up on this device."); return; }
  clearTimeout(chatCloseTimer);
  if (!open && as.open && voiceLive()) { // closing the window ends the spoken conversation
    fetch("/api/voice", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ end: true }),
    }).catch(() => {});
  }
  if (open && !as.open) { as.kb = !byVoice; as.drawn = ""; as.shown = Infinity; }
  as.open = open;
  renderAssistant();
  if (open) { loadChat(); closeChatIn(byVoice ? CHAT_CLOSE_MS : CHAT_TOUCH_MS); }
}

// The chat window always closes by itself in the end. Every opening, voice event, tap and
// key press moves the closing time; nothing cancels it. While she is listening, thinking or
// speaking it waits, so a missed "conversation ended" event cannot leave the window open.
let chatCloseAt = 0;
function closeChatIn(ms) {
  chatCloseAt = Date.now() + ms;
  clearTimeout(chatCloseTimer);
  chatCloseTimer = setTimeout(checkChatClose, ms);
}

function checkChatClose() {
  clearTimeout(chatCloseTimer);
  if (!as.open) return;
  if (voiceLive() || as.busy) chatCloseTimer = setTimeout(checkChatClose, 1000);
  else if (Date.now() >= chatCloseAt) openAssistant(false);
  else chatCloseTimer = setTimeout(checkChatClose, chatCloseAt - Date.now());
}

async function sendToAssistant() {
  const text = as.text.trim();
  if (!text || as.busy) return;
  closeChatIn(CHAT_TOUCH_MS);
  as.pending = text;
  as.pendingAfter = as.log.length ? as.log[as.log.length - 1].n : 0;
  as.text = "";
  as.busy = true;
  renderAssistant();
  let res;
  try {
    const r = await fetch("/api/assistant", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    res = await r.json();
  } catch (e) {
    res = { ok: false, error: "Player service not reachable." };
  }
  as.busy = false;
  as.pending = null;
  closeChatIn(CHAT_TOUCH_MS);
  if (!res.ok && res.error) toast(res.error);
  await loadChat();
  poll();
}

function typeKey(k) {
  if (k === "^") { as.shift = !as.shift; renderKeyboard(); return; }
  if (k === "#") { as.layer = as.layer === "abc" ? "num" : "abc"; as.shift = false; renderKeyboard(); return; }
  if (k === ">") { sendToAssistant(); return; }
  if (k === "<") as.text = as.text.slice(0, -1);
  else if (as.text.length < 300) as.text += as.shift ? k.toUpperCase() : k;
  if (as.shift) { as.shift = false; renderKeyboard(); }
  setText($("as-text"), as.text);
}

// ---- voice ----------------------------------------------------------------

// A spoken conversation opens the assistant panel and shows there as a chat; the panel
// closes by itself a while after the conversation ends.
const voice = { state: "" };

function voiceLabel() {
  if (!(st && st.voice)) return "";
  switch (voice.state) {
    case "listening": return "Listening…";
    case "thinking": return "Thinking…";
    case "speaking": return "Speaking…";
    case "muted": return "Microphone off";
    case "error": return st.voice.error || "Voice is not working";
    case "starting": return "Starting voice…";
    default: return "Say “" + st.voice.phrase + "”";
  }
}

// When she stops thinking, the mark does not snap back upright: from wherever its spin has
// got to, it whips round to upright, speeding up hard and braking only at the very end, and
// lands in the pose the next state starts from.
function finishSpin(marks, next) {
  marks.forEach(([m, from]) => {
    const to = from < 200 ? 360 : 720; // always enough of a turn left to see it whip round
    const end = next === "speaking" ? " scale(0.9)" : "";
    m.animate(
      [{ transform: "rotate(" + from + "deg)" }, { transform: "rotate(" + to + "deg)" + end }],
      { duration: 650, easing: "cubic-bezier(0.75, 0, 0.3, 1)" });
  });
}

function renderVoice() {
  const on = !!(st && st.voice);
  const next = on ? voice.state : "";
  const leavingSpin = document.body.dataset.voice === "thinking" && next !== "thinking";
  // Where each mark's spin is right now, read before the state change stops the spin.
  const marks = !leavingSpin ? [] : Array.from(document.querySelectorAll(".mark")).map((m) => {
    const t = new DOMMatrixReadOnly(getComputedStyle(m).transform);
    return [m, (Math.atan2(t.b, t.a) * 180 / Math.PI + 360) % 360];
  });
  document.body.classList.toggle("has-voice", on);
  document.body.dataset.voice = next;
  finishSpin(marks, next);
  if (as.open) renderAssistant();
}

function handleVoice(ev) {
  voice.state = ev.state;
  if (ev.state !== "speaking") document.body.style.setProperty("--lvl", 0);
  if (ev.error) toast(ev.error);
  else if (ev.missed) toast("Didn't catch that.");
  if (voiceLive()) {
    if (!as.open) openAssistant(true, true);
    else closeChatIn(CHAT_CLOSE_MS);  // counted from when she falls silent
  } else if (ev.ended && as.open) {
    // She woke but heard no request: close straight away, unless the owner is typing in it.
    if (ev.missed && !as.kb && !as.text) openAssistant(false);
    // Typing or tapping in the panel pushes this back (see the listeners below).
    else closeChatIn(ev.turns ? CHAT_CLOSE_MS : CHAT_MISS_MS);
  }
  renderVoice();
  if (ev.heard || ev.reply || ev.ended) loadChat();
  if (ev.state === "idle") poll();
}

async function toggleMic() {
  if (!(st && st.voice)) return;
  const muted = !st.voice.muted;
  try {
    await fetch("/api/voice", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ muted }),
    });
    toast(muted ? "Microphone off" : "Microphone on. Say “" + st.voice.phrase + "”.");
  } catch (e) {
    toast("Player service not reachable.");
  }
  poll();
}

// ---- rendering ------------------------------------------------------------

function chooseView() {
  if (!st) return serverDown ? "idle" : "boot";
  if (st.setup !== "ok") return "setup";
  if (!st.active || !st.track) return "idle";
  if (!st.is_playing && st.paused_for_s > IDLE_AFTER_S && performance.now() > wakeUntil) return "idle";
  return "player";
}

function render() {
  const view = chooseView();
  const changed = document.body.dataset.view !== view;
  if (changed) { // the screen being left fades out under the new one
    document.body.dataset.leaving = document.body.dataset.view || "";
    clearTimeout(closers.view);
    closers.view = setTimeout(() => { document.body.dataset.leaving = ""; }, 400);
  }
  document.body.dataset.view = view;
  document.body.classList.toggle("playing", !!(st && st.is_playing));
  document.body.classList.toggle("has-assistant", !!(st && st.assistant));
  renderVoice();
  renderSource();
  const timer = st && st.timer;
  setShown("timer-done", !!(timer && timer.done), 300);
  syncTimer(timer);
  if (timer && timer.done) setText($("timer-done-label"), timer.label + " done");
  const notice = st && st.notice;  // a reminder she brought up; stays until tapped or answered
  setShown("notice", !!notice, 300);
  if (notice) { setText($("notice-time"), notice.time); setText($("notice-text"), notice.text); }

  let note = "";
  if (serverDown) note = "Player service not reachable";
  else if (st && !st.online) note = "Offline. Retrying…";
  statusNote = view === "player" ? note : "";
  el.status.classList.toggle("on", !!statusNote);

  if (view === "setup") {
    const needId = st.setup === "need_client_id";
    setText(el.setupText, needId
      ? "Add your Spotify Client ID to config.json, then restart the server."
      : "Connect your Spotify account to get started.");
    el.login.style.display = needId ? "none" : "";
  } else if (view === "idle") {
    if (performance.now() - bg.changedAt > BG_IDLE_MS) nextBackground();
    if (!note && st) note = st.note || (st.active && st.track ? "Paused" : "Nothing playing");
    setText(el.idleNote, note);
  }

  const track = st && st.track;
  if (track && track.id !== trackId) {
    const first = trackId === null;
    trackId = track.id;
    swapTrack(track, first);
  } else if (!track) {
    trackId = null;
  }
  if (changed && view === "player") updateLine(true); // sizes are only known once visible
  tick();
}

function tick() {
  tickTimer();
  const now = new Date();
  const hm = now.getHours() + ":" + String(now.getMinutes()).padStart(2, "0");
  setText(el.clock, hm);
  setText(el.idleTime, hm);
  setText(el.idleDate, now.toLocaleDateString(undefined, { weekday: "long", month: "long", day: "numeric" }));

  if (document.body.dataset.view !== "player" || !st || !st.track) { setShown("upnext", false, 350); return; }
  const pos = position();
  const dur = st.track.duration_ms || 1;
  renderUpNext(dur - pos);
  el.fill.style.transform = "scaleX(" + (pos / dur).toFixed(4) + ")";
  setText(el.elapsed, fmt(pos));
  setText(el.remaining, "-" + fmt(dur - pos));
  updateLine(false);
}

// ---- timer ------------------------------------------------------------------
// The server says how much time is left about once a second; the page keeps its own end
// time from that, so the digits change on the second instead of whenever a reply arrives.

const timerClock = { endsAt: 0, total: 0, on: false, shown: -1 };
let statusNote = "";

function syncTimer(timer) {
  timerClock.on = !!(timer && !timer.done);
  el.timerChip.classList.toggle("on", timerClock.on);
  if (!timerClock.on) { timerClock.shown = -1; return; }
  const ms = timer.remaining_ms != null ? timer.remaining_ms : timer.remaining_s * 1000;
  const endsAt = stGotAt + ms; // on the page's clock
  if (Math.abs(endsAt - timerClock.endsAt) > 400) timerClock.endsAt = endsAt; // ignore network jitter
  timerClock.total = timer.total_s || 1;
  tickTimer();
}

function tickTimer() {
  if (!timerClock.on) return;
  const left = Math.max(0, Math.ceil((timerClock.endsAt - performance.now()) / 1000));
  if (left === timerClock.shown) return;
  timerClock.shown = left;
  setText($("timer-text"), fmt(left * 1000));
  // The hand stays put; only the ring empties (the stylesheet glides it between seconds).
  $("timer-arc").style.strokeDasharray = (100 * Math.min(1, left / timerClock.total)).toFixed(2) + " 100";
  el.timerChip.classList.toggle("soon", left <= 10);
}

// ---- up next ----------------------------------------------------------------
// Near the end of a song, ask the server what comes next and show it in a bubble.

const upnext = { forTrack: null, item: null };

async function loadUpNext(id) {
  upnext.forTrack = id;
  upnext.item = null;
  try {
    const r = await fetch("/api/next", { cache: "no-store" });
    const next = (await r.json()).next;
    if (upnext.forTrack !== id || !next) return;
    setText($("upnext-title"), next.title);
    setText($("upnext-artist"), next.artist);
    const art = $("upnext-art");
    art.classList.toggle("none", !next.art);
    if (next.art) art.src = next.art;
    upnext.item = next;
  } catch (e) { /* no bubble this time */ }
}

function renderUpNext(left) {
  const id = st && st.track ? st.track.id : null;
  if (id && st.is_playing && left < UPNEXT_FETCH_MS && upnext.forTrack !== id) loadUpNext(id);
  const show = !!id && upnext.forTrack === id && !!upnext.item && st.is_playing &&
    left < UPNEXT_SHOW_MS && left > UPNEXT_SHOW_MS - UPNEXT_FOR_MS && !as.open;
  setShown("upnext", show, 350);
}

// ---- input ----------------------------------------------------------------

$("btn-play").addEventListener("click", () => control("toggle"));
$("btn-next").addEventListener("click", () => control("next"));
$("btn-prev").addEventListener("click", () => control("previous"));
el.login.addEventListener("click", () => { location.href = "/login"; });

el.bar.addEventListener("click", (e) => {
  if (!st || !st.track) return;
  const r = el.bar.getBoundingClientRect();
  const frac = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
  control("seek", Math.round(frac * st.track.duration_ms));
});

el.lines.addEventListener("click", (e) => {
  const line = e.target.closest(".line");
  if (line && lyrics && lyrics.status === "synced") control("seek", lyrics.lines[+line.dataset.i].t);
});

$("idle").addEventListener("click", () => {
  if (st && st.active && st.track) {
    wakeUntil = performance.now() + WAKE_MS;
    render();
  } else if (st && st.setup === "ok" && st.online) {
    toast("Start playback in a Spotify app and it will show up here.");
  }
});

// Keyboard stand-ins for development on a laptop.
$("btn-assistant").addEventListener("click", () => openAssistant(true));
$("btn-mic").addEventListener("click", toggleMic);
el.status.addEventListener("click", () => { if (statusNote) toast(statusNote); });
$("as-mic").addEventListener("click", toggleMic);
$("as-close").addEventListener("click", () => openAssistant(false));
$("assistant").addEventListener("pointerdown", () => closeChatIn(CHAT_TOUCH_MS));
$("as-input").addEventListener("click", () => { as.kb = true; renderAssistant(); });
$("kb").addEventListener("pointerdown", (e) => {
  const key = e.target.closest(".key");
  if (key) { e.preventDefault(); typeKey(key.dataset.k); }
});
$("notice").addEventListener("click", () => {
  setShown("notice", false, 300);
  fetch("/api/notice/dismiss", { method: "POST" }).then(poll, poll);
});
$("timer-done").addEventListener("click", () => {
  setShown("timer-done", false, 300);
  fetch("/api/timer/cancel", { method: "POST" }).then(poll, poll);
});

document.addEventListener("keydown", (e) => {
  if (as.open) { // a real keyboard types into the assistant while it is open
    closeChatIn(CHAT_TOUCH_MS);
    if (e.key === "Escape") openAssistant(false);
    else if (e.key === "Enter") typeKey(">");
    else if (e.key === "Backspace") typeKey("<");
    else if (e.key.length === 1 && !e.metaKey && !e.ctrlKey) { as.shift = false; as.text.length < 300 && (as.text += e.key); setText($("as-text"), as.text); }
    else return;
    e.preventDefault();
    return;
  }
  if (e.code === "Space") { e.preventDefault(); control("toggle"); }
  else if (e.code === "ArrowRight") control("next");
  else if (e.code === "ArrowLeft") control("previous");
  else if (e.code === "ArrowUp") { e.preventDefault(); turnDial(1); }
  else if (e.code === "ArrowDown") { e.preventDefault(); turnDial(-1); }
});

document.addEventListener("contextmenu", (e) => e.preventDefault());
window.addEventListener("resize", () => updateLine(true));

// ---- burn-in protection ---------------------------------------------------

function shiftLayout() {
  const r = () => ((Math.random() * 2 - 1) * SHIFT_MAX_VH).toFixed(2) + "vh";
  const app = $("app");
  app.style.setProperty("--sx", r());
  app.style.setProperty("--sy", r());
}

// ---- start ----------------------------------------------------------------

setInterval(poll, POLL_MS);
setInterval(tick, TICK_MS);
setInterval(shiftLayout, SHIFT_EVERY_MS);
connectEvents();
renderKeyboard();
loadBackgrounds();
poll();
