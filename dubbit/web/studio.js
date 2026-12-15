/* dubbit Studio: record your own voice over a video, then change it into each character's voice.
   Plain JS, no build step. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtNum = (n) => Number(n || 0).toLocaleString("en-IN");
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

/* 1:02:03.4 / 2:03.4 */
function fmtT(s, digits = 1) {
  s = Math.max(0, s || 0);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  const ss = sec.toFixed(digits).padStart(digits ? 3 + digits : 2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}
function fmtLen(s) {
  s = Math.round(s || 0);
  if (s >= 3600) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
  if (s >= 60) return `${Math.floor(s / 60)} min ${s % 60 ? (s % 60) + " s" : ""}`.trim();
  return `${s} s`;
}
/* "1:02:03.5", "2:03", "75.5" -> seconds */
function parseT(str) {
  const parts = String(str).trim().split(":").map((x) => x.trim());
  if (!parts.length || parts.some((x) => x === "" || isNaN(Number(x)))) return null;
  return parts.reduce((acc, x) => acc * 60 + Number(x), 0);
}

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: opts.body instanceof FormData ? {} : { "Content-Type": "application/json" }, ...opts });
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (_) {}
    throw new Error(msg);
  }
  return r.json();
}
const post = (path, body) => api(path, { method: "POST", body: JSON.stringify(body || {}) });
const patch = (path, body) => api(path, { method: "PATCH", body: JSON.stringify(body || {}) });
const del = (path) => api(path, { method: "DELETE" });

function toast(msg, ms = 3000) {
  const t = $("#toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (t.hidden = true), ms);
}

/* confirm / input box. extra: HTML put under the text; read(): values to return */
function ask({ title, text = "", html = "", value = null, ok = "OK", danger = false, extra = "", read = null }) {
  return new Promise((resolve) => {
    $("#ask-title").textContent = title;
    $("#ask-text").innerHTML = html || (text ? esc(text) : "");
    const inp = $("#ask-input"); inp.hidden = value === null; inp.value = value ?? "";
    $("#ask-extra").innerHTML = extra;
    $("#ask-error").hidden = true;
    const okb = $("#ask-ok"); okb.textContent = ok; okb.className = `btn ${danger ? "btn-danger" : "btn-primary"}`;
    const d = $("#ask-dialog");
    const done = (v) => { d.close(); resolve(v); };
    $("#ask-form").onsubmit = (e) => {
      e.preventDefault();
      if (value !== null && !inp.value.trim()) return;
      if (read) { const v = read(); if (v instanceof Error) { $("#ask-error").textContent = v.message; $("#ask-error").hidden = false; return; } return done(v); }
      done(value === null ? true : inp.value.trim());
    };
    $("#ask-cancel").onclick = () => done(null);
    d.oncancel = () => resolve(null);
    d.showModal();
    if (value !== null) { inp.focus(); inp.select(); }
  });
}

/* ================================================================== state */
const S = {
  p: null, pid: null, info: {}, groups: [], voices: [], chars: [],
  T: 0, pps: 10, playing: false, sel: null, armed: null,
  tab: "media", poll: null, lastTask: null, recent: [],
};
const PEAKS = 50;

const clips = () => S.p?.clips || [];
const length = () => S.p?.length || 0;
const track = (id) => S.p?.tracks.find((t) => t.id === id);
const region = (id) => S.p?.regions.find((r) => r.id === id);
const clipIndexAt = (T) => {
  const cs = clips();
  for (let i = cs.length - 1; i >= 0; i--) if (T >= cs[i].start - 1e-6) return i;
  return 0;
};
const clipLen = (c) => c.out - c.in;
const media = (rel) => `/studio-media/${S.pid}/file/${rel}`;
const anySplit = () => clips().some((c) => c.split);

function audibleMap() {
  const p = S.p;
  const chans = { dialogue: p.base.dialogue, bgm: p.base.bgm };
  for (const t of p.tracks) chans[t.id] = t;
  const solo = Object.values(chans).some((c) => c.solo);
  const out = {};
  for (const [k, c] of Object.entries(chans)) out[k] = !c.mute && (c.solo || !solo);
  return out;
}

/* ================================================================== routing */
async function route() {
  stopAll();
  const m = location.hash.match(/^#\/p\/(.+)$/);
  document.body.classList.toggle("editing", !!m);
  if (m) return openProject(decodeURIComponent(m[1]));
  location.href = "/";  // the project list is on the main page
}
window.addEventListener("hashchange", route);

async function loadInfo() {
  try {
    S.info = await api("/api/info");
    $("#credits-chip").textContent = S.info.credits_left != null ? `${fmtNum(S.info.credits_left)} credits left` : "";
    $("#credits-chip").hidden = S.info.credits_left == null || S.info.mock_elevenlabs;
    const chip = $("#mode-chip");
    chip.hidden = !S.info.mock_elevenlabs;
    chip.textContent = "Test mode: voice changes are fake and free";
  } catch (_) {}
}

/* ================================================================== editor */
async function openProject(pid) {
  S.pid = pid; S.sel = null; S.armed = null; S.T = 0; S.tab = "media";
  try { S.p = await api(`/api/studio/${encodeURIComponent(pid)}`); }
  catch (e) { $("#app").innerHTML = `<div class="error">${esc(e.message)}</div>`; return; }
  S.lastTask = S.p.task?.done ? JSON.stringify(S.p.task) : null;
  renderEditor();
  loadVoices();
  api("/api/studio-recent").then((r) => { S.recent = r; if (S.tab === "media") renderSide(); }).catch(() => {});
  fitZoom();
  seek(0);
  if (S.p.busy) startPolling();
}

async function loadVoices() {
  try {
    const gid = S.p.group;
    const [voices, chars] = await Promise.all([api(`/api/groups/${gid}/voices`), api(`/api/groups/${gid}/characters`)]);
    S.voices = voices; S.chars = chars;
    renderLanes();
  } catch (e) { toast("Couldn’t load voices: " + e.message); }
}

function setProject(p) {
  S.p = p;
  if (S.sel && !(S.sel.type === "clip" ? clips().some((c) => c.id === S.sel.id) : region(S.sel.id))) S.sel = null;
  if (S.armed && !track(S.armed)) S.armed = null;
  renderHead(); renderSide(); renderLanes();
  E.resync();
  if (p.busy) startPolling();
  const t = p.task;
  if (t && t.done && JSON.stringify(t) !== S.lastTask) {
    S.lastTask = JSON.stringify(t);
    if (t.error) toast("Failed: " + t.error, 7000); else toast(t.message, 5000);
    loadInfo();
  }
}

function startPolling() {
  if (S.poll) return;
  S.poll = setInterval(async () => {
    if (!S.pid) { clearInterval(S.poll); S.poll = null; return; }
    try {
      const p = await api(`/api/studio/${encodeURIComponent(S.pid)}`);
      if (!p.busy) { clearInterval(S.poll); S.poll = null; }
      if (JSON.stringify(p) !== JSON.stringify(S.p)) setProject(p);
    } catch (_) {}
  }, 1000);
}

async function act(promise) {
  try { const p = await promise; if (p && p.id) setProject(p); return p; }
  catch (e) { toast(e.message, 5000); return null; }
}
const P = (path) => `/api/studio/${encodeURIComponent(S.pid)}${path}`;

function renderEditor() {
  $("#app").innerHTML = `<div class="ed">
    <div class="ed-head" id="ed-head"></div>
    <div class="ed-top">
      <div class="ed-side">
        <div class="tabs">
          <button class="tab" data-tab="media">Videos</button>
          <button class="tab" data-tab="sel">Selected</button>
          <button class="tab" data-tab="keys">Shortcuts</button>
        </div>
        <div class="side-body" id="side"></div>
      </div>
      <div class="ed-player" id="player">
        <video id="video" playsinline preload="auto"></video>
        <div class="empty-player" id="empty-player" hidden>Add a video to start: <br>Videos → ＋ Add video</div>
        <div class="rec-badge" id="rec-badge" hidden>REC</div>
        <div class="meter" id="meter" title="Microphone level" hidden><div></div></div>
        <div class="busy-banner" id="busy-banner" hidden></div>
      </div>
    </div>
    <div class="ed-divider" id="ed-divider" title="Drag to resize the preview and the timeline"></div>
    <div class="tl" id="tl">
      <div class="tl-heads" id="tl-heads">
        <div class="tl-ruler-head">
          <button class="mini-t" id="b-play" title="Play / pause (Space)">▶</button>
          <button class="mini-t rec" id="b-rec" title="Record on the armed track (R)">●</button>
          <span class="time" id="time">0:00.0 / 0:00.0</span>
        </div>
        <div id="lane-heads"></div>
      </div>
      <div class="tl-scroll" id="tl-scroll"><div class="tl-inner" id="tl-inner"></div></div>
    </div>
  </div>`;
  $$(".ed-side .tab").forEach((b) => b.onclick = () => { S.tab = b.dataset.tab; renderSide(); });
  E.attach($("#video"));
  $("#b-play").onclick = () => togglePlay();
  $("#b-rec").onclick = () => toggleRecord();
  bindDivider();
  const sc = $("#tl-scroll");
  sc.addEventListener("scroll", () => { $("#tl-heads").scrollTop = sc.scrollTop; drawSoon(); });
  sc.addEventListener("wheel", (e) => {
    if (!(e.altKey || e.ctrlKey)) return;  // Option + scroll, or pinch on the trackpad
    e.preventDefault();
    const rect = sc.getBoundingClientRect();
    const tAt = (sc.scrollLeft + e.clientX - rect.left) / S.pps;
    const d = e.deltaY || e.deltaX;  // Option + mouse wheel scrolls sideways on a Mac
    setZoom(S.pps * Math.exp(-d * 0.004), tAt, e.clientX - rect.left);
  }, { passive: false });
  new ResizeObserver(() => drawSoon()).observe(sc);
  renderHead(); renderSide(); renderLanes();
  $("#yt-form").onsubmit = submitYouTube;
  $("#yt-cancel").onclick = () => $("#yt-dialog").close();
}

/* ------------------------------------------------------------------ header */
function renderHead() {
  const p = S.p, el = $("#ed-head");
  if (!el) return;
  const unsplit = clips().filter((c) => !c.split && !c.original);
  const unsplitLen = unsplit.reduce((a, c) => a + clipLen(c), 0);
  const t = p.task;
  let task = "";
  const banner = $("#busy-banner");
  if (p.busy && t) {
    const pct = Math.round((t.progress || 0) * 100);
    const what = t.kind === "youtube" && /^Exporting/.test(t.message || "") ? "Exporting, then uploading"
      : { separate: "Splitting dialogue & music", convert: "Changing voice", export: "Exporting video", youtube: "Uploading to YouTube" }[t.kind] || "Working";
    const pctTxt = t.kind === "convert" ? "" : ` ${pct}%`;
    task = `<div class="ed-task busy"><span class="spin"></span><b>${what}…${pctTxt}</b><div class="progress ${t.kind === "convert" ? "indet" : ""}"><div style="width:${pct}%"></div></div><span>${esc(t.message || "")}</span></div>`;
    if (banner) { banner.hidden = false; banner.innerHTML = `<span class="spin"></span>${what}…${pctTxt}<div class="progress ${t.kind === "convert" ? "indet" : ""}"><div style="width:${pct}%"></div></div><small>${esc(t.message || "")}</small>`; }
  } else if (banner) banner.hidden = true;
  else if (t && t.error) task = `<div class="ed-task err"><span title="${esc(t.error)}">${esc({ export: "Export", convert: "Voice change", youtube: "YouTube upload" }[t.kind] || "Split")} failed: ${esc(t.error)}</span></div>`;
  const out = (p.output ? `<a class="btn btn-sm" href="${media(p.output)}" target="_blank">▶ Exported video</a><button class="btn btn-sm btn-ghost" id="h-reveal">Show in Finder</button>` : "")
    + (p.youtube ? `<a class="btn btn-sm yt-link" href="https://youtu.be/${esc(p.youtube.id)}" target="_blank" title="Uploaded ${new Date(p.youtube.at * 1000).toLocaleString()} as ${esc(p.youtube.privacy)}">▶ On YouTube</a>` : "");
  el.innerHTML = `<a class="btn btn-sm btn-ghost" href="/#/g/${encodeURIComponent(p.group)}">← ${esc(p.group_name || "Projects")}</a>
    <h1 id="h-title" title="Click to rename">${esc(p.title)}</h1>
    <span class="muted small">Cast: ${esc(p.group_name || "")}</span>
    ${task}<span class="spacer"></span>
    ${clips().length ? (unsplit.length
      ? `<button class="btn btn-sm btn-split" id="h-split" ${p.busy ? "disabled" : ""} title="Separate the actors’ voices from the music and effects">⇅ Split dialogue &amp; music${anySplit() ? ` (${unsplit.length} new part${unsplit.length > 1 ? "s" : ""})` : ""}</button>`
      : `<span class="chip" title="Every clip is split (or kept as original audio)">✓ Dialogue &amp; music split</span>`) : ""}
    ${out}
    <button class="btn btn-sm btn-ghost" id="h-voices" title="This group’s cast: name voices, add new ones">🎤 Voices</button>
    <button class="btn btn-sm btn-ghost" id="h-folder" title="${esc(p.folder)}">📁 Files</button>
    <button class="btn btn-sm btn-ghost" id="h-delete" title="Delete this project" ${p.busy ? "disabled" : ""}>🗑</button>
    <button class="btn btn-sm" id="h-export" ${p.busy || !clips().length ? "disabled" : ""}>Export video</button>
    <button class="btn btn-sm btn-yt" id="h-youtube" ${p.busy || !clips().length ? "disabled" : ""}>Upload to YouTube</button>`;
  $("#h-title").onclick = async () => {
    const v = await ask({ title: "Rename project", value: p.title, ok: "Rename" });
    if (v) act(patch(P(""), { title: v }));
  };
  if ($("#h-split")) $("#h-split").onclick = () => splitAudio(unsplitLen);
  $("#h-export").onclick = exportVideo;
  $("#h-youtube").onclick = openYouTube;
  if ($("#h-reveal")) $("#h-reveal").onclick = () => post(P("/reveal"));
  $("#h-folder").onclick = () => post(P("/open-folder"));
  $("#h-voices").onclick = () => openVoicesWindow();
  $("#h-delete").onclick = async () => {
    const ok = await ask({ title: `Delete “${p.title}”?`, text: "This deletes its folder: your recordings, the changed voices, the split audio and the exported video. Your original video files are not touched.", ok: "Delete project", danger: true });
    if (!ok) return;
    try { stopAll(); await del(P("")); location.href = `/#/g/${encodeURIComponent(p.group)}`; } catch (e) { toast(e.message); }
  };
}

async function splitAudio(len) {
  const mins = Math.max(1, Math.round(len / 60 / 3));
  let html = `Separates the actors’ voices from the music and sound effects for <b>${fmtLen(len)}</b> of video. It runs on your Mac and costs no credits. It takes about <b>${fmtLen(mins * 60)}</b>.`;
  if (len > 2 * 3600) html += `<br><br><b>That’s a lot of video.</b> If you only need one mission, cut it first: put the playhead where the mission starts and press <kbd>S</kbd> to cut, do the same where it ends, then select the pieces you don’t need and press <kbd>Delete</kbd>. Only what’s left gets split.`;
  const ok = await ask({ title: "Split dialogue and music?", html, ok: "Split" });
  if (ok) act(post(P("/separate")));
}

async function exportVideo() {
  let chk;
  try { chk = await api(P("/export")); } catch (e) { return toast(e.message); }
  let html = `Makes one video file of the whole timeline (<b>${fmtLen(chk.length)}</b>) with what you hear now: muted tracks stay silent. Videos of different sizes are fitted to the size of the main video.`;
  if (chk.not_converted) html += `<br><br><b>${chk.not_converted} recording${chk.not_converted > 1 ? "s" : ""}</b> (${esc(chk.not_converted_tracks.join(", "))}) ${chk.not_converted > 1 ? "aren’t" : "isn’t"} in the character’s voice yet and will be in your own voice.`;
  const ok = await ask({ title: "Export video?", html, ok: "Export" });
  if (ok) act(post(P("/export")));
}

/* ------------------------------------------------------------------ YouTube */
const YT = { info: null, poll: null };
async function openYouTube() {
  const d = $("#yt-dialog");
  $("#yt-body").innerHTML = `<p class="muted">Loading…</p>`;
  $("#yt-error").hidden = true;
  $("#yt-ok").disabled = true;
  d.showModal();
  try { YT.info = await api(P("/youtube")); } catch (e) { $("#yt-body").innerHTML = `<p class="error">${esc(e.message)}</p>`; return; }
  drawYouTube(true);
}
function ytForm() {  // what's typed in the form now
  const v = (id) => $(id)?.value ?? "";
  return { title: v("#yt-title").trim(), description: v("#yt-desc"),
    tags: v("#yt-tags").split(",").map((x) => x.trim()).filter(Boolean),
    privacy: $("input[name=yt-priv]:checked")?.value || "private",
    playlist: v("#yt-pl"), new_playlist: v("#yt-pl-new").trim() };
}
function drawYouTube(fresh = false) {
  const i = YT.info, keep = fresh ? null : ytForm();
  const m = keep ? { ...keep } : { ...i.meta, tags: i.meta.tags || [] };
  const ch = i.channel?.title || "the channel you signed in with";
  const when = (s) => new Date(s * 1000).toLocaleString();
  let html = "";
  if (!i.configured) {
    html = `<p class="error">YouTube isn’t set up: add your Google OAuth client file at <code>secrets/client_secret.json</code> (see README).</p>`;
  } else if (!i.connected) {
    html = `<div class="yt-connect"><p>Connect your YouTube channel first. Google’s sign-in opens in a new tab; pick the channel there and come back.</p>
      <button type="button" class="btn btn-primary" id="yt-connect">Connect YouTube</button>
      <p class="muted small" id="yt-wait" hidden><span class="spin"></span> Waiting for you to sign in…</p></div>`;
  } else {
    const notes = [];
    if (i.uploaded) notes.push(`<b>Already uploaded</b> on ${when(i.uploaded.at)}: <a href="https://youtu.be/${esc(i.uploaded.id)}" target="_blank">open it</a>. Uploading again makes a <b>second</b> video.`);
    if (i.needs_export) notes.push(`It will <b>export the video first</b> (${fmtLen(i.check.length)} of timeline), then upload.`);
    if (i.needs_export && i.check.not_converted) notes.push(`<b>${i.check.not_converted} recording${i.check.not_converted > 1 ? "s" : ""}</b> (${esc(i.check.not_converted_tracks.join(", "))}) ${i.check.not_converted > 1 ? "aren’t" : "isn’t"} in the character’s voice yet and will be in your own voice.`);
    const pls = i.playlists || [];
    const plSel = keep ? keep.playlist : (i.group_playlist && pls.some((x) => x.id === i.group_playlist.id) ? i.group_playlist.id : "");
    const plHtml = !i.can_playlist
      ? `<div class="muted small">To add videos to a playlist, dubbit needs one more permission. <a id="yt-reconnect">Reconnect YouTube</a> (pick the same channel).</div>`
      : `<select id="yt-pl"><option value="">No playlist</option>${pls.map((x) => `<option value="${esc(x.id)}" ${x.id === plSel ? "selected" : ""}>${esc(x.title)}${x.privacy && x.privacy !== "public" ? ` (${esc(x.privacy)})` : ""}</option>`).join("")}
          <option value="__new" ${plSel === "__new" ? "selected" : ""}>＋ New playlist…</option></select>
         <input type="text" id="yt-pl-new" placeholder="Playlist name, e.g. GTA 5 Hindi Dub" value="${esc(keep?.new_playlist || "")}" ${plSel === "__new" ? "" : "hidden"}>
         ${i.playlist_error ? `<div class="muted small">Couldn’t load your playlists: ${esc(i.playlist_error)}</div>` : ""}
         <span class="hint">Remembered for every video in ${esc(S.p.group_name || "this group")}.</span>`;
    html = `<div class="yt-ch">Uploads to <b>${esc(ch)}</b> · <a id="yt-switch">Switch channel</a></div>
      ${notes.length ? `<div class="yt-notes">${notes.map((n) => `<div>${n}</div>`).join("")}</div>` : ""}
      <label class="field"><span>Title <em id="yt-count"></em></span><input type="text" id="yt-title" maxlength="100" value="${esc(m.title)}"></label>
      <div class="yt-write"><button type="button" class="btn btn-sm" id="yt-ai">✨ Write in Hindi with Claude</button><span class="muted small" id="yt-ai-note">Uses your Claude plan, not ElevenLabs credits. Fills in the title, description and tags.</span></div>
      <label class="field"><span>Description</span><textarea id="yt-desc" rows="5">${esc(m.description)}</textarea></label>
      <label class="field"><span>Tags</span><input type="text" id="yt-tags" value="${esc((m.tags || []).join(", "))}"><span class="hint">Separated by commas.</span></label>
      <div class="field"><span>Visibility</span><div class="yt-priv">
        ${[["private", "Private", "Only you. Check it on YouTube, then make it public there."], ["unlisted", "Unlisted", "Anyone with the link."], ["public", "Public", "Everyone."]].map(([v, l, h]) =>
          `<label class="${m.privacy === v ? "on" : ""}"><input type="radio" name="yt-priv" value="${v}" ${m.privacy === v ? "checked" : ""}><b>${l}</b><span>${h}</span></label>`).join("")}
      </div></div>
      <label class="field"><span>Playlist</span>${plHtml}</label>
      <p class="muted small">Marked as <b>not made for kids</b>, category Gaming, language Hindi.</p>`;
  }
  $("#yt-body").innerHTML = html;
  $("#yt-ok").disabled = !i.connected || S.p.busy;
  $("#yt-ok").textContent = i.needs_export ? "Export & upload" : "Upload";
  const count = () => { const n = $("#yt-title")?.value.length || 0; if ($("#yt-count")) $("#yt-count").textContent = `${n}/100`; };
  count();
  $("#yt-title")?.addEventListener("input", count);
  $$("input[name=yt-priv]").forEach((r) => r.onchange = () => $$(".yt-priv label").forEach((l) => l.classList.toggle("on", l.contains($("input[name=yt-priv]:checked")))));
  if ($("#yt-pl")) $("#yt-pl").onchange = () => { $("#yt-pl-new").hidden = $("#yt-pl").value !== "__new"; if (!$("#yt-pl-new").hidden) $("#yt-pl-new").focus(); };
  const signIn = async (switching) => {
    if (switching) { try { await post("/api/youtube/disconnect"); } catch (e) { return toast(e.message); } }
    window.open("/youtube/connect", "_blank");
    YT.info.connected = false; drawYouTube(true);
    $("#yt-wait").hidden = false; $("#yt-connect").hidden = true;
    waitForSignIn();
  };
  if ($("#yt-connect")) $("#yt-connect").onclick = () => signIn(false);
  if ($("#yt-switch")) $("#yt-switch").onclick = () => signIn(true);
  if ($("#yt-reconnect")) $("#yt-reconnect").onclick = () => signIn(true);
  if ($("#yt-ai")) $("#yt-ai").onclick = async () => {
    const b = $("#yt-ai"); b.disabled = true; b.innerHTML = `<span class="spin"></span> Writing…`;
    try {
      const r = await post(P("/youtube/write"));
      $("#yt-title").value = (r.title || "").slice(0, 100); $("#yt-desc").value = r.description || ""; $("#yt-tags").value = (r.tags || []).join(", ");
      count(); $("#yt-ai-note").textContent = "Written. Change anything you like.";
    } catch (e) { toast(e.message, 6000); }
    b.disabled = false; b.textContent = "✨ Write again";
  };
}
function waitForSignIn() {
  clearInterval(YT.poll);
  YT.poll = setInterval(async () => {
    if (!$("#yt-dialog").open) return clearInterval(YT.poll);
    try {
      const i = await api(P("/youtube"));
      if (i.connected) { clearInterval(YT.poll); YT.info = i; drawYouTube(true); toast(`Connected: ${i.channel?.title || "YouTube"}`); }
    } catch (e) { /* keep waiting */ }
  }, 3000);
}
async function submitYouTube(e) {
  e.preventDefault();
  const f = ytForm(), err = $("#yt-error");
  const fail = (m) => { err.textContent = m; err.hidden = false; };
  if (!f.title) return fail("Give the video a title.");
  if (/[<>]/.test(f.title + f.description)) return fail("YouTube doesn’t allow < or > in the title or description.");
  if (f.playlist === "__new" && !f.new_playlist) return fail("Name the new playlist.");
  if (YT.info.uploaded) {
    $("#yt-dialog").close();
    const ok = await ask({ title: "Upload it again?", text: "This video is already on YouTube. Uploading again makes a second copy there.", ok: "Upload again" });
    if (!ok) return;
  }
  const body = { title: f.title, description: f.description, tags: f.tags, privacy: f.privacy,
    playlist_id: f.playlist === "__new" ? "" : f.playlist, new_playlist: f.playlist === "__new" ? f.new_playlist : "" };
  try { setProject(await post(P("/youtube"), body)); } catch (e2) { if ($("#yt-dialog").open) return fail(e2.message); return toast(e2.message, 6000); }
  if ($("#yt-dialog").open) $("#yt-dialog").close();
}

/* ------------------------------------------------------------------ side panel */
function renderSide() {
  const el = $("#side");
  if (!el) return;
  $$(".ed-side .tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === S.tab));
  if (S.tab === "media") return sideMedia(el);
  if (S.tab === "keys") return sideKeys(el);
  return sideSel(el);
}

function sideMedia(el) {
  const p = S.p;
  const inProj = new Set(Object.values(p.sources).map((s) => s.path));
  const recent = S.recent.filter((r) => !inProj.has(r.path));
  const srcs = Object.entries(p.sources);
  el.innerHTML = `    <div class="side-row"><button class="btn btn-sm btn-primary" id="m-add-end" ${p.busy ? "disabled" : ""}>＋ Add video at the end…</button>
    <button class="btn btn-sm" id="m-add-start" ${p.busy ? "disabled" : ""}>＋ At the start…</button></div>
    <details><summary class="tip">Or paste a file path</summary><div class="side-row"><input type="text" id="m-path" placeholder="/Users/you/Movies/gta.mp4"><button class="btn btn-sm" id="m-path-add">Add</button></div></details>
    ${srcs.length ? `<div style="height:10px"></div>${srcs.map(([sid, s]) => `<div class="src-item"><div class="grow" title="${esc(s.path)}"><b>${esc(s.name)}</b><div class="muted small">${fmtLen(s.duration)} · ${s.width}×${s.height} · ${Math.round(s.fps)} fps</div></div>
      <button class="btn btn-sm btn-ghost m-again" data-path="${esc(s.path)}" ${p.busy ? "disabled" : ""} title="Add this video again at the end">＋ Again</button></div>`).join("")}` : ""}
    ${recent.length ? `<h4>From your other studio projects</h4>${recent.slice(0, 8).map((r) => `<div class="src-item"><div class="grow" title="${esc(r.path)}"><b>${esc(r.name)}</b><div class="muted small">${fmtLen(r.duration)}</div></div>
      <button class="btn btn-sm btn-ghost m-recent" data-where="start" data-path="${esc(r.path)}" ${p.busy ? "disabled" : ""}>＋ Start</button><button class="btn btn-sm btn-ghost m-recent" data-where="end" data-path="${esc(r.path)}" ${p.busy ? "disabled" : ""}>＋ End</button></div>`).join("")}` : ""}
`;
  const add = async (where, path) => {
    if (!path) {
      toast("Choose the video in the window that opened…", 8000);
      try { path = (await post("/api/studio-pick")).path; } catch (e) { return toast(e.message); }
      $("#toast").hidden = true;
      if (!path) return;
    }
    const before = clips().length;
    const p2 = await act(post(P("/clips"), { path, where }));
    if (p2 && before === 0) { fitZoom(); seek(0); }
    else if (p2 && where === "start") seek(0);
  };
  $("#m-add-end").onclick = () => add("end");
  $("#m-add-start").onclick = () => add("start");
  $("#m-path-add").onclick = () => { const v = $("#m-path").value.trim(); if (v) add("end", v); };
  $$(".m-again").forEach((b) => b.onclick = () => add("end", b.dataset.path));
  $$(".m-recent").forEach((b) => b.onclick = () => add(b.dataset.where, b.dataset.path));
}

function sideKeys(el) {
  el.innerHTML = `<div class="keys">
    <kbd>Space</kbd><span>Play / pause (stops recording)</span>
    <kbd>R</kbd><span>Record on the armed track (●)</span>
    <kbd>← →</kbd><span>Move 1 s (Shift: 10 s, Alt: one frame)</span>
    <kbd>Home</kbd><span>Go to start (End: go to the end)</span>
    <kbd>S</kbd><span>Cut the selected recording, or the video, at the playhead</span>
    <kbd>Delete</kbd><span>Delete the selected clip or recording</span>
    <kbd>Z</kbd><span>Show the whole timeline</span>
    <kbd>+ −</kbd><span>Zoom (or Option + scroll, or pinch)</span>
    <kbd>Esc</kbd><span>Clear the selection</span></div>
    <h4>Recording</h4>
    <p class="tip">Wear headphones, or the microphone hears the video too. Arm a character’s track with <b>●</b>, put the playhead a little before the line and press <kbd>R</kbd>. You hear the video while you speak. Keep the original dialogue track on to follow the actor’s timing.</p>
    <p class="tip">Drag a recording to move it. Drag its edges to trim it. Silence in a recording is free: it is cut out before anything is sent to ElevenLabs.</p>`;
}

function sideSel(el) {
  const p = S.p;
  if (!S.sel) { el.innerHTML = `<p class="tip">Click a video clip or a recording on the timeline to see it here.</p>`; return; }
  if (S.sel.type === "clip") {
    const c = clips().find((x) => x.id === S.sel.id);
    const s = p.sources[c.src];
    const i = clips().indexOf(c);
    el.innerHTML = `<h4>Video clip</h4><div><b>${esc(s.name)}</b> <span class="muted small">${s.width}×${s.height}</span></div>
      <div class="kv"><label>From</label><input type="text" id="c-in" value="${fmtT(c.in, 2)}">
      <label>To</label><input type="text" id="c-out" value="${fmtT(c.out, 2)}">
      <label>Length</label><span>${fmtT(clipLen(c), 2)}</span>
      <label>On timeline</label><span>${fmtT(c.start, 1)} – ${fmtT(c.start + clipLen(c), 1)}</span>
      <label>Audio</label><span>${c.split ? "Split into dialogue and music" : c.original ? "Original audio (not split)" : c.has_stem ? "Original audio" : "Not split yet"}</span></div>
      <p class="tip">From / To are times in the source video. Type a time like 1:23:45.5 and press Enter.</p>
      <div class="side-row"><button class="btn btn-sm" id="c-cut">✂ Cut at playhead</button></div>
      <div class="side-row"><button class="btn btn-sm" id="c-l" ${i === 0 ? "disabled" : ""}>◀ Move earlier</button><button class="btn btn-sm" id="c-r" ${i === clips().length - 1 ? "disabled" : ""}>Move later ▶</button><button class="btn btn-sm" id="c-dup">Duplicate</button></div>
      ${!c.split && !c.original ? `<div class="side-row"><button class="btn btn-sm btn-split" id="c-split" ${p.busy ? "disabled" : ""}>⇅ Split dialogue &amp; music</button></div>` : ""}
      <label class="check small"><input type="checkbox" id="c-orig" ${c.original ? "checked" : ""}> Keep this clip’s original audio (don’t split it; good for an intro)</label>
      <div class="side-row"><button class="btn btn-sm btn-ghost" id="c-del" style="color:var(--red)">Delete clip</button></div>`;
    const range = (k, v) => { const t = parseT(v); if (t == null) return toast("Type a time like 1:23:45.5"); clipAct(c.id, { action: "range", [k]: t }); };
    $("#c-in").onkeydown = (e) => { if (e.key === "Enter") range("a", e.target.value); };
    $("#c-out").onkeydown = (e) => { if (e.key === "Enter") range("b", e.target.value); };
    $("#c-cut").onclick = () => clipAct(c.id, { action: "split", at: S.T });
    $("#c-l").onclick = () => clipAct(c.id, { action: "move", dir: -1 });
    $("#c-r").onclick = () => clipAct(c.id, { action: "move", dir: 1 });
    $("#c-dup").onclick = () => clipAct(c.id, { action: "duplicate" });
    if ($("#c-split")) $("#c-split").onclick = () => $("#h-split")?.click();
    $("#c-orig").onchange = (e) => clipAct(c.id, { action: "original", original: e.target.checked });
    $("#c-del").onclick = () => clipAct(c.id, { action: "delete" });
    return;
  }
  const r = region(S.sel.id), t = track(r.track);
  const state = r.ready ? `In ${esc(t.name)}’s voice` : r.conv ? "Changed with an older voice or trim: change it again" : "Your voice: not changed yet";
  el.innerHTML = `<h4>Recording</h4>
    <div class="kv"><label>Character</label><select id="r-track">${p.tracks.map((x) => `<option value="${x.id}" ${x.id === r.track ? "selected" : ""}>${esc(x.name)}</option>`).join("")}</select>
    <label>Starts at</label><input type="text" id="r-start" value="${fmtT(r.start, 2)}">
    <label>Length</label><span>${fmtT(r.dur, 2)}</span>
    <label>Voice</label><span>${state}</span></div>
    ${r.orphan ? `<p class="error small">The video under this recording was cut away. Move it or delete it.</p>` : ""}
    <div class="side-row"><button class="btn btn-sm" id="r-play">▶ Play from here</button><button class="btn btn-sm" id="r-cut">✂ Cut at playhead</button></div>
    <div class="side-row"><button class="btn btn-sm btn-primary" id="r-conv" ${r.ready || !t.voice_id || p.busy ? "disabled" : ""}>Change just this one</button></div>
    <div class="side-row"><button class="btn btn-sm btn-ghost" id="r-del" style="color:var(--red)">Delete recording</button></div>`;
  $("#r-track").onchange = (e) => act(patch(P(`/regions/${r.id}`), { track: e.target.value }));
  $("#r-start").onkeydown = (e) => { if (e.key === "Enter") { const v = parseT(e.target.value); if (v != null) act(patch(P(`/regions/${r.id}`), { start: v })); } };
  $("#r-play").onclick = () => { seek(r.start); play(); };
  $("#r-cut").onclick = () => act(patch(P(`/regions/${r.id}`), { split_at: S.T }));
  $("#r-conv").onclick = () => convertTrack(t.id, [r.id]);
  $("#r-del").onclick = () => deleteRegion(r.id);
}

async function clipAct(cid, body) {
  if (S.p.busy) return toast("Wait until the current job finishes");
  return act(post(P(`/clips/${cid}`), body));
}

/* ------------------------------------------------------------------ timeline */
const LANE_H = { v: 54, a: 58, c: 86 };

function lanes() {
  const out = [{ key: "video", kind: "v" }];
  out.push({ key: "bgm", kind: "a" });  // music & effects on top, the original voices under it
  if (anySplit()) out.push({ key: "dialogue", kind: "a" });
  for (const t of S.p.tracks) out.push({ key: t.id, kind: "c", track: t });
  return out;
}

/* "in the cast" = you named the voice in this group, or a character uses it (same as the Voices window) */
const inCast = (v) => !v.hidden && (v.renamed || (v.used_by || []).length > 0);
const castName = (v) => v.renamed ? v.name : ((v.used_by || []).join(" / ") || v.name);
const ADD_VOICE = "__add_voice";
function voiceOptions(sel, withAdd = true) {
  const cast = S.voices.filter(inCast).sort((a, b) => castName(a).localeCompare(castName(b)));
  const o = (v) => `<option value="${esc(v.voice_id)}" ${v.voice_id === sel ? "selected" : ""}>${esc(castName(v))}</option>`;
  const inList = cast.some((v) => v.voice_id === sel);
  const cur = sel && !inList ? S.voices.find((v) => v.voice_id === sel) : null;
  return `<option value="">${cast.length ? "Choose a voice…" : "No cast yet"}</option>
    ${sel && !inList ? `<option value="${esc(sel)}" selected>${esc(cur ? cur.name : "Current voice")}</option>` : ""}
    ${cast.map(o).join("")}
    ${withAdd ? `<option value="${ADD_VOICE}">＋ Add a voice…</option>` : ""}`;
}

/* the Voices window (cast, all voices, find more), the same one as in the rest of the app */
function openVoicesWindow(tab = null) {
  if ($("#voices-frame")) return;
  const f = document.createElement("iframe");
  f.id = "voices-frame";
  f.src = `/?embed=voices&gid=${encodeURIComponent(S.p.group)}&name=${encodeURIComponent(S.p.group_name || "")}${tab ? `&tab=${tab}` : ""}`;
  document.body.appendChild(f);
}
window.addEventListener("message", async (e) => {
  if (e.origin !== location.origin || !e.data || e.data.type !== "dubbit-voices-closed") return;
  const f = $("#voices-frame");
  if (f) f.parentNode.removeChild(f);
  if (S.p) { await loadVoices(); renderLanes(); }
});

const converting = (tid) => S.p.busy && S.p.task?.kind === "convert" && (!S.p.task.track || S.p.task.track === tid);

function renderLanes() {
  const heads = $("#tl-heads"), inner = $("#tl-inner");
  if (!heads || !S.p) return;
  const p = S.p, ls = lanes();
  const hear = audibleMap();
  const pending = (t) => p.regions.filter((r) => r.track === t.id && !r.ready).length;
  $("#lane-heads").innerHTML = ls.map((l) => {
    const h = LANE_H[l.kind];
    if (l.key === "video") return `<div class="lane-head" style="height:${h}px"><div class="row"><span class="nm">Video</span><span class="muted">${clips().length} clip${clips().length === 1 ? "" : "s"}</span></div></div>`;
    if (l.kind === "a") {
      const b = p.base[l.key];
      const name = l.key === "dialogue" ? "Dialogue (original actors)" : anySplit() ? "Music & effects" : "Original audio";
      const canSplit = l.key === "bgm" && clips().some((c) => !c.split && !c.original);
      return `<div class="lane-head" style="height:${h}px"><div class="row"><span class="nm">${name}</span>${canSplit ? `<button class="mini split-lane" ${p.busy ? "disabled" : ""} title="Split into dialogue and music &amp; effects">⇅ Split</button>` : ""}</div>
        <div class="row"><button class="mini ${b.mute ? "on-m" : ""}" data-base="${l.key}" data-k="mute" title="Mute">M</button><button class="mini ${b.solo ? "on-s" : ""}" data-base="${l.key}" data-k="solo" title="Solo">S</button>
        <input type="range" min="0" max="2" step="0.05" value="${b.vol}" data-base="${l.key}" data-k="vol" title="Volume"><span class="muted">${Math.round(b.vol * 100)}%</span></div></div>`;
    }
    const t = l.track, n = pending(t);
    return `<div class="lane-head lane-c-head" style="height:${h}px;${hear[t.id] ? "" : "opacity:.7"}" data-track="${t.id}" data-id="${t.id}">
      <div class="row"><span class="grip" title="Drag to move this track up or down">⋮⋮</span><span class="dot" style="background:${t.color}"></span><span class="nm t-name" data-id="${t.id}" title="Double-click to rename">${esc(t.name)}</span>
        <button class="mini arm ${S.armed === t.id ? "on-r" : ""}" data-arm="${t.id}" title="Arm: record on this track">●</button>
        <button class="mini ${t.mute ? "on-m" : ""}" data-track="${t.id}" data-k="mute" title="Mute">M</button><button class="mini ${t.solo ? "on-s" : ""}" data-track="${t.id}" data-k="solo" title="Solo">S</button>
        <button class="mini" data-deltrack="${t.id}" title="Delete track">✕</button></div>
      <div class="row"><select data-voice="${t.id}" title="The voice your recordings are changed into">${voiceOptions(t.voice_id)}</select></div>
      <div class="row"><span class="seg" title="Hear your own voice or the changed voice"><button data-play="${t.id}" data-v="raw" class="${t.play === "raw" ? "on" : ""}">Mine</button><button data-play="${t.id}" data-v="converted" class="${t.play !== "raw" ? "on" : ""}">Changed</button></span>
        <input type="range" min="0" max="2" step="0.05" value="${t.vol}" data-track="${t.id}" data-k="vol" title="Volume">
        ${converting(t.id) ? `<span class="mini conv ready working"><span class="spin"></span> Changing…</span>`
          : `<button class="mini conv ${n ? "ready" : ""}" data-conv="${t.id}" ${!n || p.busy ? "disabled" : ""} title="Change your recordings on this track into ${esc(t.name)}’s voice">Change voice${n ? ` (${n})` : ""}</button>`}</div></div>`;
  }).join("") + `<div class="lane-add"><button class="btn btn-sm" id="add-track">＋ Add character track</button></div>`;

  // right side
  const W = Math.max(length() * S.pps + 300, $("#tl-scroll").clientWidth);
  inner.style.width = `${W}px`;
  const st = clips();
  const splitting = p.busy && p.task?.kind === "separate";
  const laneHtml = ls.map((l) => {
    const h = LANE_H[l.kind];
    let blocks = "";
    if (l.key === "video") {
      blocks = st.map((c) => {
        const s = p.sources[c.src];
        return `<div class="blk blk-v ${S.sel?.type === "clip" && S.sel.id === c.id ? "sel" : ""}" data-clip="${c.id}" style="left:${c.start * S.pps}px;width:${Math.max(2, clipLen(c) * S.pps)}px"><span class="lbl">${esc(s.name)} · ${fmtT(c.in, 0)}–${fmtT(c.out, 0)}</span></div>`;
      }).join("");
    } else if (l.key === "dialogue") {
      blocks = st.map((c) => c.split ? `<div class="blk blk-dia" data-seek style="left:${c.start * S.pps}px;width:${Math.max(2, clipLen(c) * S.pps)}px"><span class="lbl">Dialogue</span></div>`
        : `<div class="blk blk-none" data-seek style="left:${c.start * S.pps}px;width:${Math.max(2, clipLen(c) * S.pps)}px"><span class="lbl">${c.original ? "kept as original" : "not split"}</span></div>`).join("");
    } else if (l.key === "bgm") {
      blocks = st.map((c) => c.split ? `<div class="blk blk-bgm" data-seek style="left:${c.start * S.pps}px;width:${Math.max(2, clipLen(c) * S.pps)}px"><span class="lbl">Music &amp; effects</span></div>`
        : `<div class="blk blk-orig ${splitting && !c.original ? "splitting" : ""}" data-seek style="left:${c.start * S.pps}px;width:${Math.max(2, clipLen(c) * S.pps)}px"><span class="lbl">${splitting && !c.original ? `Splitting… ${Math.round((p.task.progress || 0) * 100)}%` : `Original audio${anySplit() ? " (not split)" : ""}`}</span></div>`).join("");
    } else {
      const t = l.track;
      blocks = p.regions.filter((r) => r.track === t.id).map((r) => {
        const cls = [r.orphan ? "orphan" : "", converting(t.id) && !r.ready ? "converting" : t.play === "raw" ? "raw" : !r.ready ? "stale" : "", S.sel?.type === "region" && S.sel.id === r.id ? "sel" : ""].join(" ");
        return `<div class="blk blk-r ${cls}" data-region="${r.id}" style="left:${r.start * S.pps}px;width:${Math.max(3, r.dur * S.pps)}px;border-color:${t.color};background:${t.color}1a;color:${t.color}">
          <span class="h l"></span><span class="lbl">${esc(t.name)}</span><span class="h r"></span></div>`;
      }).join("");
    }
    return `<div class="lane lane-${l.kind}" data-lane="${l.key}" style="height:${h}px"><canvas class="wave"></canvas>${blocks}</div>`;
  }).join("");
  inner.innerHTML = `<div class="tl-ruler" id="ruler"><canvas></canvas></div>${laneHtml}<div class="playhead" id="playhead"></div>`;
  $("#empty-player").hidden = !!clips().length;

  bindLaneHeads();
  bindTimeline();
  updatePlayhead(); drawSoon();
}

function bindLaneHeads() {
  $$("[data-base]").forEach((el) => {
    const k = el.dataset.k, which = el.dataset.base;
    if (k === "vol") el.onchange = () => act(patch(P(`/base/${which}`), { vol: +el.value }));
    else el.onclick = () => act(patch(P(`/base/${which}`), { [k]: !S.p.base[which][k] }));
  });
  $$(".lane-head [data-track][data-k]").forEach((el) => {
    const k = el.dataset.k, id = el.dataset.track;
    if (k === "vol") el.onchange = () => act(patch(P(`/tracks/${id}`), { vol: +el.value }));
    else el.onclick = () => act(patch(P(`/tracks/${id}`), { [k]: !track(id)[k] }));
  });
  $$("[data-arm]").forEach((el) => el.onclick = () => { S.armed = S.armed === el.dataset.arm ? null : el.dataset.arm; renderLanes(); });
  $$("[data-play]").forEach((el) => el.onclick = () => act(patch(P(`/tracks/${el.dataset.play}`), { play: el.dataset.v })));
  $$("[data-voice]").forEach((el) => el.onchange = () => {
    if (el.value === ADD_VOICE) { el.value = track(el.dataset.voice).voice_id || ""; return openVoicesWindow("all"); }
    act(patch(P(`/tracks/${el.dataset.voice}`), { voice_id: el.value }));
  });
  $$("[data-conv]").forEach((el) => el.onclick = () => convertTrack(el.dataset.conv));
  $$("[data-deltrack]").forEach((el) => el.onclick = async () => {
    const t = track(el.dataset.deltrack);
    const n = S.p.regions.filter((r) => r.track === t.id).length;
    const ok = await ask({ title: `Delete ${t.name}’s track?`, text: n ? `Its ${n} recording${n > 1 ? "s" : ""} will be deleted too. This can’t be undone.` : "It has no recordings.", ok: "Delete", danger: true });
    if (ok) act(del(P(`/tracks/${t.id}`)));
  });
  $$(".t-name").forEach((el) => el.ondblclick = async () => {
    const t = track(el.dataset.id);
    const v = await ask({ title: "Rename character", value: t.name, ok: "Rename" });
    if (v) act(patch(P(`/tracks/${t.id}`), { name: v }));
  });
  $("#add-track").onclick = addTrack;
  bindTrackDrag();
  $$(".split-lane").forEach((b) => b.onclick = () => $("#h-split")?.click());
}

async function addTrack() {
  const used = new Set(S.p.tracks.map((t) => t.name.toLowerCase()));
  const chars = S.chars.filter((c) => !used.has(c.name.toLowerCase()));
  setTimeout(() => { $("#ask-input").placeholder = "Character name, e.g. Trevor"; }, 0);
  const res = await ask({
    title: "Add a character track", value: "", ok: "Add track",
    html: "One track per character. Your recordings on it are changed into this character’s voice.",
    extra: `<datalist id="char-list">${chars.map((c) => `<option value="${esc(c.name)}">`).join("")}</datalist>
      ${chars.length ? `<div class="side-row">${chars.map((c) => `<button type="button" class="btn btn-sm pick-char" data-name="${esc(c.name)}" data-voice="${esc(c.voice_id || "")}">${esc(c.name)}</button>`).join("")}</div>` : ""}
      <label class="field"><span>Voice</span><select id="nt-voice">${voiceOptions("", false)}</select><span class="hint">From this group’s cast. For a new voice, use 🎤 Voices at the top.</span></label>`,
    read: () => ({ name: $("#ask-input").value.trim(), voice_id: $("#nt-voice").value }),
  }).finally(() => {});
  $("#ask-input").placeholder = "";
  if (!res || !res.name) return;
  const p = await act(post(P("/tracks"), res));
  if (p) { const t = p.tracks[p.tracks.length - 1]; S.armed = t.id; renderLanes(); toast(`Added ${t.name}. Its track is armed: press R to record.`); }
}
document.addEventListener("click", (e) => {
  const b = e.target.closest(".pick-char");
  if (!b) return;
  $("#ask-input").value = b.dataset.name;
  if (b.dataset.voice) $("#nt-voice").value = b.dataset.voice;
});
document.addEventListener("input", (e) => {
  if (e.target.id !== "ask-input" || !$("#nt-voice")) return;
  const c = S.chars.find((x) => x.name.toLowerCase() === e.target.value.trim().toLowerCase());
  if (c && c.voice_id) $("#nt-voice").value = c.voice_id;
});
$("#ask-input").setAttribute("list", "char-list");

/* drag a character's track up or down by its ⋮⋮ grip */
function bindTrackDrag() {
  const box = $("#lane-heads");
  let drag = null;
  $$(".lane-c-head", box).forEach((el) => {
    const grip = $(".grip", el);
    grip.onmousedown = (e) => {
      e.preventDefault();
      const heads = $$(".lane-c-head", box);
      drag = { el, ids: heads.map((h) => h.dataset.id), y0: e.clientY, moved: false };
      el.classList.add("dragging-head");
      const move = (ev) => {
        const over = $$(".lane-c-head", box).find((h) => { const r = h.getBoundingClientRect(); return ev.clientY >= r.top && ev.clientY < r.bottom; });
        if (!over || over === el) return;
        const r = over.getBoundingClientRect();
        box.insertBefore(el, ev.clientY > r.top + r.height / 2 ? over.nextSibling : over);
        drag.moved = true;
      };
      const up = async () => {
        window.removeEventListener("mousemove", move); window.removeEventListener("mouseup", up);
        el.classList.remove("dragging-head");
        const ids = $$(".lane-c-head", box).map((h) => h.dataset.id);
        if (drag.moved && ids.join() !== drag.ids.join()) await act(api(P("/tracks-order"), { method: "PUT", body: JSON.stringify({ ids }) }));
        else renderLanes();
        drag = null;
      };
      window.addEventListener("mousemove", move);
      window.addEventListener("mouseup", up);
    };
  });
}

/* drag the line between the preview and the timeline */
function bindDivider() {
  const ed = $(".ed"), div = $("#ed-divider");
  const apply = (h) => {
    const max = ed.clientHeight - 160;
    h = clamp(h, 140, Math.max(140, max));
    ed.style.setProperty("--top-h", `${h}px`);
    return h;
  };
  const saved = +localStorage.getItem("studio-top-h");
  if (saved) apply(saved);
  div.onmousedown = (e) => {
    e.preventDefault();
    const y0 = e.clientY, h0 = $(".ed-top").getBoundingClientRect().height;
    document.body.classList.add("resizing");
    const move = (ev) => { apply(h0 + ev.clientY - y0); drawSoon(); };
    const up = () => {
      window.removeEventListener("mousemove", move); window.removeEventListener("mouseup", up);
      document.body.classList.remove("resizing");
      localStorage.setItem("studio-top-h", Math.round($(".ed-top").getBoundingClientRect().height));
    };
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", up);
  };
}

/* mouse on the timeline: seek, select, drag recordings */
function bindTimeline() {
  const inner = $("#tl-inner"), sc = $("#tl-scroll");
  const tAt = (clientX) => (clientX - inner.getBoundingClientRect().left) / S.pps;
  inner.onmousedown = (e) => {
    if (e.button !== 0) return;
    const rb = e.target.closest("[data-region]");
    if (rb) return dragRegion(e, rb);
    const cb = e.target.closest("[data-clip]");
    if (cb) { select({ type: "clip", id: cb.dataset.clip }); }
    // scrub
    const move = (ev) => seek(tAt(ev.clientX));
    move(e);
    const up = () => { window.removeEventListener("mousemove", move); window.removeEventListener("mouseup", up); };
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", up);
  };
  void sc;
}

function select(sel) {
  S.sel = sel;
  S.tab = sel ? "sel" : S.tab;
  $$(".blk.sel").forEach((b) => b.classList.remove("sel"));
  if (sel) {
    const b = $(sel.type === "clip" ? `[data-clip="${sel.id}"]` : `[data-region="${sel.id}"]`);
    if (b) b.classList.add("sel");
  }
  renderSide();
}

function dragRegion(e, el) {
  const r = region(el.dataset.region);
  select({ type: "region", id: r.id });
  const mode = e.target.classList.contains("l") ? "l" : e.target.classList.contains("r") ? "r" : "move";
  const x0 = e.clientX, s0 = r.start, off0 = r.off || 0, dur0 = r.dur, full = r.src_dur || (off0 + dur0);
  let moved = false, nv = { start: s0, off: off0, dur: dur0 };
  el.classList.add("dragging");
  const move = (ev) => {
    const d = (ev.clientX - x0) / S.pps;
    if (Math.abs(ev.clientX - x0) > 2) moved = true;
    if (mode === "move") nv = { start: Math.max(0, s0 + d), off: off0, dur: dur0 };
    else if (mode === "l") { const dd = clamp(d, -off0, dur0 - 0.1); nv = { start: s0 + dd, off: off0 + dd, dur: dur0 - dd }; }
    else nv = { start: s0, off: off0, dur: clamp(dur0 + d, 0.1, full - off0) };
    el.style.left = `${nv.start * S.pps}px`; el.style.width = `${Math.max(3, nv.dur * S.pps)}px`;
  };
  const up = async () => {
    window.removeEventListener("mousemove", move); window.removeEventListener("mouseup", up);
    el.classList.remove("dragging");
    if (!moved) { seek((e.clientX - $("#tl-inner").getBoundingClientRect().left) / S.pps); return; }
    const body = mode === "move" ? { start: nv.start } : { start: nv.start, off: nv.off, dur: nv.dur };
    await act(patch(P(`/regions/${r.id}`), body));
  };
  window.addEventListener("mousemove", move);
  window.addEventListener("mouseup", up);
}

/* ------------------------------------------------------------------ zoom & drawing */
const PPS_MIN = () => Math.max(0.002, ($("#tl-scroll")?.clientWidth || 1000) * 0.9 / Math.max(10, length()));
const PPS_MAX = 400;
function setZoom(pps, tAnchor = S.T, px = null) {
  const sc = $("#tl-scroll");
  pps = clamp(pps, PPS_MIN(), PPS_MAX);
  const screenX = px ?? (tAnchor * S.pps - sc.scrollLeft);
  S.pps = pps;
  renderLanes();
  sc.scrollLeft = Math.max(0, tAnchor * pps - screenX);
}
function fitZoom() { setZoom(PPS_MIN(), 0, 0); }

let drawPending = false;
function drawSoon() { if (!drawPending) { drawPending = true; requestAnimationFrame(() => { drawPending = false; drawAll(); }); } }

const peakCache = new Map();
function getPeaks(url) {
  let e = peakCache.get(url);
  if (!e) {
    e = { data: null };
    peakCache.set(url, e);
    const load = () => fetch(url).then(async (r) => {
      if (!r.ok) return;
      const partial = r.headers.get("X-Partial") === "1";
      e.data = new Uint8Array(await r.arrayBuffer());
      drawSoon();
      if (partial && S.pid) setTimeout(load, 3000);  // still being made: fetch the rest
    }).catch(() => peakCache.delete(url));
    load();
  }
  return e.data;
}
const filePeaks = (rel) => `/studio-media/${S.pid}/peaks/${rel}`;

function drawAll() {
  const sc = $("#tl-scroll");
  if (!sc || !S.p) return;
  const W = sc.clientWidth, x0 = sc.scrollLeft, dpr = window.devicePixelRatio || 1;
  const t0 = x0 / S.pps, t1 = (x0 + W) / S.pps;
  // ruler
  const rc = $("#ruler canvas");
  if (rc) {
    rc.style.left = `${x0}px`; rc.width = W * dpr; rc.height = 26 * dpr; rc.style.width = `${W}px`; rc.style.height = "26px";
    const g = rc.getContext("2d"); g.scale(dpr, dpr); g.clearRect(0, 0, W, 26);
    const steps = [0.1, 0.2, 0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200];
    const step = steps.find((s) => s * S.pps >= 80) || 7200;
    g.fillStyle = "#8a8a8f"; g.strokeStyle = "#c9c8c2"; g.font = "11px -apple-system, sans-serif";
    for (let t = Math.floor(t0 / step) * step; t <= t1; t += step) {
      const x = t * S.pps - x0;
      g.beginPath(); g.moveTo(x + 0.5, 16); g.lineTo(x + 0.5, 26); g.stroke();
      g.fillText(fmtT(t, step < 1 ? 1 : 0), x + 3, 12);
      for (let k = 1; k < 5; k++) { const xx = x + k * step * S.pps / 5; g.beginPath(); g.moveTo(xx + 0.5, 22); g.lineTo(xx + 0.5, 26); g.stroke(); }
    }
  }
  // waveforms
  for (const lane of $$(".lane")) {
    const cv = $("canvas.wave", lane);
    const H = lane.clientHeight;
    cv.style.left = `${x0}px`; cv.width = W * dpr; cv.height = H * dpr; cv.style.width = `${W}px`; cv.style.height = `${H}px`;
    const g = cv.getContext("2d"); g.scale(dpr, dpr); g.clearRect(0, 0, W, H);
    const key = lane.dataset.lane;
    const items = [];
    if (key === "dialogue" || key === "bgm") {
      for (const c of clips()) {
        if (c.split) items.push({ start: c.start, dur: clipLen(c), url: filePeaks(c.stem[key]), off: c.in - c.stem.a, color: key === "dialogue" ? "#15803d" : "#6d28d9" });
        else if (key === "bgm") items.push({ start: c.start, dur: clipLen(c), url: `/studio-media/${S.pid}/srcpeaks/${c.src}`, off: c.in, color: "#57534e" });
      }
    } else if (key !== "video") {
      const t = track(key);
      if (!t) continue;
      for (const r of S.p.regions) if (r.track === key) {
        const useConv = t.play !== "raw" && r.conv && r.ready;
        items.push({ start: r.start, dur: r.dur, url: filePeaks(useConv ? r.conv.file : r.file), off: useConv ? (r.off || 0) - r.conv.off : (r.off || 0), color: t.color });
      }
    }
    for (const it of items) {
      const a = Math.max(it.start, t0), b = Math.min(it.start + it.dur, t1);
      if (b <= a) continue;
      const pk = getPeaks(it.url);
      if (!pk) continue;
      g.fillStyle = it.color; g.globalAlpha = 0.55;
      const mid = H / 2, amp = H / 2 - 6;
      const xa = Math.floor(a * S.pps - x0), xb = Math.ceil(b * S.pps - x0);
      for (let x = xa; x < xb; x++) {
        const ta = (x + x0) / S.pps - it.start + it.off, tb = (x + 1 + x0) / S.pps - it.start + it.off;
        let i0 = Math.floor(ta * PEAKS), i1 = Math.max(i0 + 1, Math.floor(tb * PEAKS));
        i0 = Math.max(0, i0); i1 = Math.min(pk.length, i1);
        let m = 0;
        for (let i = i0; i < i1; i++) if (pk[i] > m) m = pk[i];
        const h = Math.max(0.5, (m / 255) * amp);
        g.fillRect(x, mid - h, 1, h * 2);
      }
      g.globalAlpha = 1;
    }
  }
  updatePlayhead();
}

function updatePlayhead() {
  const ph = $("#playhead");
  if (ph) ph.style.left = `${S.T * S.pps}px`;
  const tm = $("#time");
  if (tm) tm.textContent = `${fmtT(S.T)} / ${fmtT(length())}`;
}
function followPlayhead() {
  const sc = $("#tl-scroll");
  if (!sc) return;
  const x = S.T * S.pps;
  if (x < sc.scrollLeft || x > sc.scrollLeft + sc.clientWidth - 40) sc.scrollLeft = Math.max(0, x - 80);
}

/* ------------------------------------------------------------------ cutting */
async function cutAtPlayhead() {
  if (S.sel?.type === "region") {
    const r = region(S.sel.id);
    if (r && S.T > r.start + 0.05 && S.T < r.start + r.dur - 0.05) return act(patch(P(`/regions/${r.id}`), { split_at: S.T }));
  }
  const c = clips()[clipIndexAt(S.T)];
  if (!c) return;
  const p = await clipAct(c.id, { action: "split", at: S.T });
  if (p) toast("Cut. Select a piece and press Delete to remove it.");
}
async function deleteSelected() {
  if (!S.sel) return toast("Select a clip or a recording first");
  if (S.sel.type === "region") return deleteRegion(S.sel.id);
  const p = await clipAct(S.sel.id, { action: "delete" });
  if (p) select(null);
}
async function deleteRegion(rid) {
  const ok = await ask({ title: "Delete this recording?", text: "The recording and its changed voice are deleted. This can’t be undone.", ok: "Delete", danger: true });
  if (!ok) return;
  if (await act(del(P(`/regions/${rid}`)))) select(null);
}

/* ------------------------------------------------------------------ voice change */
async function convertTrack(tid, regions = null) {
  const t = track(tid);
  if (!t.voice_id) return toast(`Choose a voice for ${t.name} first`);
  let plan;
  try { plan = await api(P(`/tracks/${tid}/convert`) + (regions ? `?regions=${regions.join(",")}` : "")); } catch (e) { return toast(e.message); }
  if (!plan.regions) return toast(`Everything on ${t.name}’s track is already in that voice`);
  if (plan.sent <= 0) {
    const ok = await ask({ title: "No speech found", text: "These recordings seem silent. Nothing would be sent. Mark them as done anyway?", ok: "OK" });
    if (!ok) return;
  }
  const voice = S.voices.find((v) => v.voice_id === plan.voice_id)?.name || plan.voice_name;
  const cost = plan.mock ? "free (test mode)" : `about ${fmtNum(plan.credits)} credits`;
  const html = `<div class="conv-sum">
      <div><span>Recordings</span><b>${plan.regions} · ${fmtT(plan.recorded)}</b></div>
      <div><span>Your speech sent (silence cut out)</span><b>${fmtT(plan.sent)}</b></div>
      <div><span>Requests to ElevenLabs</span><b>${plan.requests}</b></div>
      <div><span>Cost</span><b>${cost}</b></div>
      ${plan.credits_left != null ? `<div><span>Credits left</span><b>${fmtNum(plan.credits_left)}</b></div>` : ""}</div>
      <div class="small muted">Voice: <b>${esc(voice)}</b>. ElevenLabs charges for each minute of audio it changes. The silence in your recordings is removed first, so only <b>${fmtT(plan.sent)}</b> of the ${fmtT(plan.recorded)} you recorded is billed. A recording you don’t change again is never billed again.</div>`;
  const ok = await ask({ title: `Change into ${t.name}’s voice?`, html, ok: plan.mock ? "Change voice" : `Change voice (${fmtNum(plan.credits)} credits)` });
  if (!ok) return;
  act(post(P(`/tracks/${tid}/convert`), { approve: plan.credits, regions }));
}

/* ================================================================== playback engine */
const E = {
  ctx: null, video: null, aDia: null, aBgm: null, gV: null, gD: null, gB: null, gT: new Map(),
  idx: 0, anchor: null, sched: new Map(), bufs: new Map(), raf: 0, switching: false,
  mic: null, node: null, rec: null, level: 0,

  attach(video) {
    this.video = video;
    this.aDia = new Audio(); this.aBgm = new Audio();
    for (const a of [this.aDia, this.aBgm]) { a.preload = "auto"; }
    this.ctxReady = false;
    video.addEventListener("error", () => { if (video.getAttribute("src")) toast("This video can’t play in the browser (its format). It can still be cut and exported.", 6000); });
  },
  ensure() {
    if (this.ctx) return;
    this.ctx = new (window.AudioContext || window.webkitAudioContext)({ latencyHint: "interactive" });
    const ctx = this.ctx;
    this.master = ctx.createGain(); this.master.connect(ctx.destination);
    const wire = (el) => { const g = ctx.createGain(); ctx.createMediaElementSource(el).connect(g); g.connect(this.master); return g; };
    this.gV = wire(this.video); this.gD = wire(this.aDia); this.gB = wire(this.aBgm);
    this.gains();
  },
  trackGain(id) {
    let g = this.gT.get(id);
    if (!g) { g = this.ctx.createGain(); g.connect(this.master); this.gT.set(id, g); }
    return g;
  },
  gains() {
    if (!this.ctx || !S.p) return;
    const hear = audibleMap(), c = clips()[this.idx];
    const bgmVol = hear.bgm ? S.p.base.bgm.vol : 0, diaVol = hear.dialogue ? S.p.base.dialogue.vol : 0;
    const split = c && c.split;
    this.master.gain.value = this.rec ? 0 : 1;  // silence while recording, so nothing leaks into the mic
    this.gV.gain.value = split ? 0 : bgmVol;
    this.gD.gain.value = split ? diaVol : 0;
    this.gB.gain.value = split ? bgmVol : 0;
    for (const t of S.p.tracks) {
      const recHere = this.rec && this.rec.track === t.id;
      this.trackGain(t.id).gain.value = hear[t.id] && !recHere ? t.vol : 0;
    }
  },
  resync() {  // project changed: volumes, and recordings may have moved
    this.gains();
    if (S.playing) { this.unschedule(); }
    const sig = JSON.stringify(clips().map((c) => [c.id, c.src, c.in, c.out, c.split]));
    if (sig !== this.sig) { this.sig = sig; if (!S.playing && clips().length) this.load(clipIndexAt(S.T), S.T); }
  },
  setTime(el, t) {
    if (el.readyState >= 1) { try { el.currentTime = t; } catch (_) {} }
    else el.addEventListener("loadedmetadata", () => { try { el.currentTime = t; } catch (_) {} }, { once: true });
  },
  load(i, T) {
    const c = clips()[i];
    if (!c) return;
    this.idx = i;
    const url = `/studio-media/${S.pid}/source/${c.src}`;
    if (this.video.dataset.src !== url) { this.video.src = url; this.video.dataset.src = url; }
    this.setTime(this.video, c.in + (T - c.start));
    for (const [el, key] of [[this.aDia, "dialogue"], [this.aBgm, "bgm"]]) {
      if (c.split) {
        const u = media(c.stem[key]);
        if (el.dataset.src !== u) { el.src = u; el.dataset.src = u; }
        this.setTime(el, c.in - c.stem.a + (T - c.start));
      } else if (!el.paused) el.pause();
    }
    this.gains();
  },
  async start() {
    this.ensure();
    await this.ctx.resume();
    const c = clips()[this.idx];
    const waits = [this.video.play().catch(() => {})];
    if (c.split) waits.push(this.aDia.play().catch(() => {}), this.aBgm.play().catch(() => {}));
    await Promise.all(waits);
    this.anchor = { ctx: this.ctx.currentTime, tl: this.now() };
    this.unschedule();
  },
  now() {
    const c = clips()[this.idx];
    return c ? c.start + (this.video.currentTime - c.in) : 0;
  },
  pause() {
    this.video.pause(); this.aDia.pause(); this.aBgm.pause();
    this.unschedule();
  },
  unschedule() {
    for (const n of this.sched.values()) { try { n.stop(); } catch (_) {} }
    this.sched.clear();
  },
  buffer(url) {
    let e = this.bufs.get(url);
    if (!e) {
      e = { buf: null };
      this.bufs.set(url, e);
      fetch(url).then((r) => r.arrayBuffer()).then((b) => this.ctx.decodeAudioData(b)).then((buf) => { e.buf = buf; }).catch(() => this.bufs.delete(url));
    }
    if (this.bufs.size > 60) { const first = this.bufs.keys().next().value; if (first !== url) this.bufs.delete(first); }
    return e.buf;
  },
  schedule(T) {
    if (!this.anchor) return;
    const ctx = this.ctx;
    for (const r of S.p.regions) {
      const t = track(r.track);
      if (!t || this.sched.has(r.id)) continue;
      if (r.start + r.dur <= T || r.start > T + 3) {
        if (r.start > T + 3 && r.start < T + 20) this.buffer(this.urlFor(r, t));  // fetch ahead
        continue;
      }
      const conv = t.play !== "raw" && r.conv && r.ready;
      const buf = this.buffer(this.urlFor(r, t));
      if (!buf) continue;
      let when = this.anchor.ctx + (r.start - this.anchor.tl), off = conv ? (r.off || 0) - r.conv.off : (r.off || 0), dur = r.dur;
      if (when < ctx.currentTime) { const d = ctx.currentTime - when; when += d; off += d; dur -= d; }
      if (dur <= 0.02) continue;
      const src = ctx.createBufferSource();
      src.buffer = buf; src.connect(this.trackGain(t.id));
      src.start(when, off, dur);
      this.sched.set(r.id, src);
    }
  },
  urlFor(r, t) { return media(t.play !== "raw" && r.conv && r.ready ? r.conv.file : r.file); },
};

function seek(T) {
  T = clamp(T || 0, 0, Math.max(0, length() - 0.001));
  S.T = T;
  if (S.playing) S.from = T;  // jumped while playing: stopping comes back here
  if (!clips().length) { updatePlayhead(); return; }
  const wasPlaying = S.playing;
  if (wasPlaying) { E.pause(); }
  E.load(clipIndexAt(T), T);
  updatePlayhead();
  if (wasPlaying) E.start();
}

async function play() {
  if (!clips().length || S.playing) return;
  if (S.T >= length() - 0.05) seek(0);
  S.from = S.T;  // where the playhead goes back to when you stop
  S.playing = true;
  $("#b-play").textContent = "❚❚";
  E.load(clipIndexAt(S.T), S.T);
  await E.start();
  cancelAnimationFrame(E.raf);
  E.raf = requestAnimationFrame(tick);
}
function pause(back = true) {
  if (!S.playing) return;
  S.playing = false;
  cancelAnimationFrame(E.raf);
  E.pause();
  const b = $("#b-play"); if (b) b.textContent = "▶";
  if (back && S.from != null) seek(S.from);  // stop = back to where you pressed play
  else updatePlayhead();
}
function togglePlay() { if (E.rec) return stopRecording(); S.playing ? pause() : play(); }

async function tick() {
  if (!S.playing) return;
  const cs = clips(), c = cs[E.idx];
  if (!c) return pause();
  const vt = E.video.currentTime;
  if (!E.switching && (vt >= c.out - 0.02 || E.video.ended)) {
    if (E.idx + 1 >= cs.length) { S.T = length(); pause(); if (E.rec) stopRecording(); return; }
    E.switching = true;
    const nx = cs[E.idx + 1];
    const contiguous = nx.src === c.src && Math.abs(nx.in - vt) < 0.15 && !!nx.split === !!c.split && (!nx.split || nx.stem.dialogue === c.stem.dialogue);
    if (contiguous) { E.idx += 1; E.gains(); }
    else { E.pause(); E.load(E.idx + 1, nx.start); await E.start(); }
    E.switching = false;
  } else if (!E.switching) {
    S.T = c.start + vt - c.in;
    // keep the split tracks with the picture
    if (c.split) {
      const want = c.in - c.stem.a + (vt - c.in);
      for (const a of [E.aDia, E.aBgm]) if (a.readyState >= 2 && Math.abs(a.currentTime - want) > 0.08) a.currentTime = want;
    }
    // keep recordings with the picture
    if (E.anchor) {
      const pred = E.anchor.tl + (E.ctx.currentTime - E.anchor.ctx);
      if (Math.abs(pred - S.T) > 0.06) { E.anchor = { ctx: E.ctx.currentTime, tl: S.T }; E.unschedule(); }
    }
    E.schedule(S.T);
    updatePlayhead(); followPlayhead(); updateRecBox();
  }
  E.raf = requestAnimationFrame(tick);
}

function stopAll() {
  if (E.rec) { E.rec = null; E.node?.port.postMessage({ cmd: "stop" }); }
  if (S.playing) pause();
  clearInterval(S.poll); S.poll = null;
}

/* ================================================================== recording */
const WORKLET = `
class Rec extends AudioWorkletProcessor {
  constructor() { super(); this.on = false; this.buf = []; this.n = 0; this.first = null; this.k = 0; this.peak = 0;
    this.port.onmessage = (e) => {
      if (e.data.cmd === "start") { this.on = true; this.first = null; this.buf = []; this.n = 0; }
      else if (e.data.cmd === "stop") { this.flush(); this.on = false; this.port.postMessage({ type: "stopped" }); }
    };
  }
  flush() {
    if (!this.n) return;
    const out = new Float32Array(this.n); let o = 0;
    for (const b of this.buf) { out.set(b, o); o += b.length; }
    this.port.postMessage({ type: "data", first: this.first, data: out }, [out.buffer]);
    this.buf = []; this.n = 0;
  }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch) {
      for (let i = 0; i < ch.length; i++) { const v = Math.abs(ch[i]); if (v > this.peak) this.peak = v; }
      if (++this.k >= 8) { this.port.postMessage({ type: "level", v: this.peak }); this.k = 0; this.peak = 0; }
      if (this.on) {
        if (this.first === null) this.first = currentFrame;
        this.buf.push(new Float32Array(ch)); this.n += ch.length;
        if (this.n >= 32768) this.flush();
      }
    }
    return true;
  }
}
registerProcessor("rec", Rec);`;

async function ensureMic() {
  E.ensure();
  if (E.node) return;
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false, channelCount: 1 } });
  E.mic = stream;
  const url = URL.createObjectURL(new Blob([WORKLET], { type: "application/javascript" }));
  await E.ctx.audioWorklet.addModule(url);
  const node = new AudioWorkletNode(E.ctx, "rec", { numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1, channelCountMode: "explicit" });
  E.ctx.createMediaStreamSource(stream).connect(node);
  const sink = E.ctx.createGain(); sink.gain.value = 0; node.connect(sink); sink.connect(E.ctx.destination);
  node.port.onmessage = (e) => {
    const m = e.data;
    if (m.type === "level") { E.level = m.v; const bar = $("#meter > div"); if (bar) { bar.style.width = `${Math.min(100, Math.sqrt(m.v) * 100)}%`; bar.style.background = m.v > 0.9 ? "var(--red)" : "var(--green)"; } }
    else if (m.type === "data" && E.recBuf) { if (E.recBuf.first == null) E.recBuf.first = m.first; E.recBuf.chunks.push(m.data); }
    else if (m.type === "stopped" && E.recBuf?.done) E.recBuf.done();
  };
  E.node = node;
  $("#meter").hidden = false;
}

async function toggleRecord() { E.rec ? stopRecording() : startRecording(); }

async function startRecording() {
  if (!clips().length) return toast("Add a video first");
  if (!S.armed) {
    if (S.p.tracks.length === 1) S.armed = S.p.tracks[0].id;
    else return toast(S.p.tracks.length ? "Arm a character’s track first: press its ● button" : "Add a character track first (bottom left)");
    renderLanes();
  }
  if (S.playing) pause(false);  // record from here, not from where play started
  try { await ensureMic(); } catch (e) { return toast("No microphone: " + e.message, 6000); }
  E.recBuf = { chunks: [], first: null };
  E.rec = { track: S.armed };
  E.node.port.postMessage({ cmd: "start" });
  await play();
  E.rec.anchor = { ...E.anchor };
  E.rec.t0 = S.T;
  E.gains();
  $("#b-rec").classList.add("on"); $("#b-rec").textContent = "■";
  $("#rec-badge").hidden = false;
  $("#rec-badge").textContent = `REC · ${track(S.armed).name} · sound off`;
}

function updateRecBox() {
  if (!E.rec) return;
  const lane = $(`.lane[data-lane="${E.rec.track}"]`);
  if (!lane) return;
  let box = $(".blk-rec", lane);
  if (!box) { box = document.createElement("div"); box.className = "blk-rec"; lane.appendChild(box); }
  box.style.left = `${E.rec.t0 * S.pps}px`; box.style.width = `${Math.max(2, (S.T - E.rec.t0) * S.pps)}px`;
}

async function stopRecording() {
  const rec = E.rec, buf = E.recBuf;
  if (!rec) return;
  E.rec = null;
  const stopped = new Promise((res) => { buf.done = res; });
  E.node.port.postMessage({ cmd: "stop" });
  pause();
  E.gains();
  $("#b-rec").classList.remove("on"); $("#b-rec").textContent = "●";
  $("#rec-badge").hidden = true;
  await Promise.race([stopped, new Promise((r) => setTimeout(r, 1000))]);
  const n = buf.chunks.reduce((a, c) => a + c.length, 0);
  const sr = E.ctx.sampleRate;
  if (n < sr * 0.3 || buf.first == null) { renderLanes(); return toast("Too short: nothing was recorded"); }
  const data = new Float32Array(n); let o = 0;
  for (const c of buf.chunks) { data.set(c, o); o += c.length; }
  // where the first sample belongs on the timeline (minus the time sound takes to reach you and come back)
  const trackLat = E.mic?.getAudioTracks()[0]?.getSettings?.().latency || 0;
  const lat = (E.ctx.outputLatency || 0) + (E.ctx.baseLatency || 0) + trackLat;
  const start = rec.anchor.tl + (buf.first / sr - rec.anchor.ctx) - lat;
  const fd = new FormData();
  fd.append("start", String(Math.max(0, start)));
  fd.append("file", wavBlob(data, sr), "take.wav");
  toast("Saving the recording…");
  const p = await act(api(P(`/tracks/${rec.track}/record`), { method: "POST", body: fd }));
  if (p) {
    const mine = p.regions.filter((r) => r.track === rec.track).sort((a, b) => (b.created || 0) - (a.created || 0))[0];
    if (mine) select({ type: "region", id: mine.id });
    toast(`Saved (${fmtT(n / sr)}). Press Space at the start of it to hear it.`);
  }
}

function wavBlob(f32, sr) {
  const n = f32.length, buf = new ArrayBuffer(44 + n * 2), v = new DataView(buf);
  const w = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
  w(0, "RIFF"); v.setUint32(4, 36 + n * 2, true); w(8, "WAVE"); w(12, "fmt ");
  v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true); v.setUint32(24, sr, true);
  v.setUint32(28, sr * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true); w(36, "data"); v.setUint32(40, n * 2, true);
  for (let i = 0; i < n; i++) { const s = clamp(f32[i], -1, 1); v.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true); }
  return new Blob([buf], { type: "audio/wav" });
}

/* ================================================================== keyboard */
document.addEventListener("keydown", (e) => {
  if (!S.p || !$("#tl")) return;
  if (e.target.closest("input, select, textarea") || $("dialog[open]")) return;
  if (e.metaKey || e.ctrlKey) return;
  const k = e.key;
  const frame = 1 / (Object.values(S.p.sources)[0]?.fps || 30);
  if (k === " ") { e.preventDefault(); togglePlay(); }
  else if (k === "r" || k === "R") { e.preventDefault(); toggleRecord(); }
  else if (k === "ArrowLeft") { e.preventDefault(); seek(S.T - (e.shiftKey ? 10 : e.altKey ? frame : 1)); followPlayhead(); }
  else if (k === "ArrowRight") { e.preventDefault(); seek(S.T + (e.shiftKey ? 10 : e.altKey ? frame : 1)); followPlayhead(); }
  else if (k === "Home") { seek(0); followPlayhead(); }
  else if (k === "End") { seek(length()); followPlayhead(); }
  else if (k === "s" || k === "S") cutAtPlayhead();
  else if (k === "Delete" || k === "Backspace") { e.preventDefault(); deleteSelected(); }
  else if (k === "z" || k === "Z") fitZoom();
  else if (k === "+" || k === "=") setZoom(S.pps * 1.5);
  else if (k === "-" || k === "_") setZoom(S.pps / 1.5);
  else if (k === "Escape") select(null);
});
window.addEventListener("beforeunload", (e) => { if (E.rec) { e.preventDefault(); e.returnValue = ""; } });

loadInfo();
route();
