/* dubbit UI — plain JS, no build step. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTime = (s) => { s = Math.max(0, s || 0); const m = Math.floor(s / 60); return `${m}:${String(Math.floor(s % 60)).padStart(2, "0")}`; };
const fmtNum = (n) => Number(n || 0).toLocaleString("en-IN");

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (_) {}
    throw new Error(msg);
  }
  return r.json();
}

function toast(msg, ms = 2600) {
  const t = $("#toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (t.hidden = true), ms);
}

const PALETTE = ["#e8590c", "#1d4ed8", "#15803d", "#9333ea", "#be123c", "#0f766e", "#a16207", "#4338ca", "#c2410c", "#0369a1"];
function colorFor(name) {
  let h = 0; for (const c of String(name || "?")) h = (h * 31 + c.charCodeAt(0)) >>> 0;
  return PALETTE[h % PALETTE.length];
}
const initials = (n) => String(n || "?").split(/\s+/).map((w) => w[0]).join("").slice(0, 2).toUpperCase();

const PIPE = ["extract", "separate", "transcribe", "speakers", "translate", "estimate", "synthesize", "mix"];
const STAGES = [
  { key: "prepare", label: "Prepare", steps: ["extract", "separate", "transcribe"], title: "Preparing the audio" },
  { key: "cast", label: "Cast", steps: ["speakers"], title: "Identifying the characters" },
  { key: "script", label: "Hindi script", steps: ["translate"], title: "Writing the Hindi script" },
  { key: "record", label: "Record voices", steps: ["estimate", "synthesize"], title: "Recording the Hindi voices" },
  { key: "final", label: "Final video", steps: ["mix"], title: "Mixing the final video" },
];

const S = { info: {}, voices: null, chars: [], job: null, id: null, tab: "watch", poll: null, sig: "",
            audio: new Audio(), playing: null, filter: { q: "", who: "", bad: false }, videoMode: "dubbed" };

/* ------------------------------------------------------------------ header */
async function loadInfo() {
  try {
    const before = JSON.stringify([S.info.youtube_connected, S.info.youtube_channel, S.info.credits_left]);
    S.info = await api("/api/info");
    // the project's action card shows YouTube/credit details: redraw it when they change
    if (S.id && S.job && $("#p-action") && before !== JSON.stringify([S.info.youtube_connected, S.info.youtube_channel, S.info.credits_left]))
      renderAction(S.job);
    const c = $("#credits-chip");
    c.textContent = S.info.credits_left != null ? `${fmtNum(S.info.credits_left)} credits left` : "ElevenLabs not connected";
    const m = $("#mode-chip");
    const mock = [S.info.mock_elevenlabs && "ElevenLabs", S.info.mock_claude && "Claude"].filter(Boolean);
    m.hidden = false;
    if (!mock.length) { m.textContent = S.info.claude_backend === "api" ? "Claude: API key (paid)" : "Claude: your plan"; m.className = "chip"; return; }
    m.className = "chip chip-warn";
    m.textContent = `Test mode: ${mock.join(" + ")} not used`;
  } catch (_) {}
}

function statusBadge(j) {
  const map = {
    running: ["Working", "b-running"], needs_voices: ["Needs voices", "b-voices"],
    needs_approval: ["Ready to record", "b-approval"], error: ["Failed", "b-error"],
    stopped: ["Stopped", "b-stopped"], new: ["Queued", "b-new"],
    claude_limit: ["Waiting for Claude", "b-approval"],
    needs_review: ["Review script", "b-approval"],
    done: j.pending_changes ? ["Changes not applied", "b-changes"] : ["Ready", "b-done"],
    studio: j.youtube_id ? ["On YouTube", "b-done"] : j.has_output ? ["Exported", "b-done"] : ["In progress", "b-new"],
    studio_error: ["Failed", "b-error"],
  };
  const [t, c] = map[j.status] || [j.status, "b-new"];
  return `<span class="badge ${c}">${t}</span>`;
}

function overallProgress(j) {
  if (j.kind === "studio") return j.progress || 0;
  if (j.status === "done") return 1;
  const i = PIPE.indexOf(j.step);
  return i < 0 ? 0 : (i + (j.progress || 0)) / PIPE.length;
}

/* ------------------------------------------------------------------ router */
function route() {
  clearInterval(S.poll);
  S.audio.pause();
  const m = location.hash.match(/^#\/p\/([^/?]+)(?:\?tab=(\w+))?/);
  const g = location.hash.match(/^#\/g\/([^/?]+)/);
  if (m) { S.gid = null; S.id = decodeURIComponent(m[1]); S.tab = m[2] || S.tab; renderProject(true); }
  else if (g) renderGroup(decodeURIComponent(g[1]));
  else renderHome();
}
window.addEventListener("hashchange", route);

/* ------------------------------------------------------------------ home */
/* drag to reorder: works for the folder grid and the project list */
function makeSortable(box, sel, save) {
  let dragEl = null, moved = false;
  $$(sel, box).forEach((el) => {
    el.draggable = true;
    el.addEventListener("dragstart", (e) => {
      dragEl = el; moved = false; S.dragging = true;
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", el.dataset.id);
      setTimeout(() => el.classList.add("dragging"), 0);
    });
    el.addEventListener("dragend", async () => {
      el.classList.remove("dragging");
      dragEl = null; S.dragging = false;
      if (!moved) return;
      try { await save($$(sel, box).map((x) => x.dataset.id)); } catch (err) { toast(err.message); }
    });
  });
  box.addEventListener("dragover", (e) => {
    if (!dragEl) return;
    e.preventDefault();
    const t = e.target.closest(sel);
    if (!t || t === dragEl || t.parentElement !== box) return;
    const r = t.getBoundingClientRect();
    const grid = getComputedStyle(box).display === "grid";
    const after = grid ? e.clientX - r.left > r.width / 2 : e.clientY - r.top > r.height / 2;
    const ref = after ? t.nextSibling : t;
    if (ref !== dragEl) { box.insertBefore(dragEl, ref); moved = true; }
  });
  box.addEventListener("drop", (e) => dragEl && e.preventDefault());
}

async function renameGroup(g, after) {
  const name = await ask({ title: "Rename group", value: g.name, ok: "Rename" });
  if (!name || name === g.name) return;
  try { await api(`/api/groups/${encodeURIComponent(g.id)}`, { method: "PATCH", body: JSON.stringify({ name }) }); S.groups = null; toast("Group renamed"); after(); }
  catch (e) { toast(e.message); }
}
async function renameProject(j, after) {
  const name = await ask({ title: "Rename project", value: j.name, ok: "Rename" });
  if (!name || name === j.name) return;
  const req = j.kind === "studio" ? [`/api/studio/${encodeURIComponent(j.id)}`, { title: name }] : [`/api/jobs/${encodeURIComponent(j.id)}`, { name }];
  try { await api(req[0], { method: "PATCH", body: JSON.stringify(req[1]) }); toast("Project renamed"); after(); }
  catch (e) { toast(e.message); }
}

// the list page currently shown (home = all groups, or one group's projects)
function refreshList() { if (!S.id) (S.gid ? renderGroup(S.gid) : renderHome()); }
const NEEDS_YOU = ["needs_voices", "needs_approval", "needs_review", "claude_limit", "error", "stopped", "studio_error"];
/* a studio project (your own voice) opens in the Studio editor */
const openProject = (j) => { if (j.kind === "studio") location.href = `/studio#/p/${encodeURIComponent(j.id)}`; else location.hash = `#/p/${encodeURIComponent(j.id)}`; };

async function newGroup() {
  const name = await ask({ title: "New project group", text: "For example a game: GTA V, Red Dead Redemption 2… Videos in a group share characters and voices.", value: "", ok: "Create group" });
  if (!name) return;
  try {
    const g = await api("/api/groups", { method: "POST", body: JSON.stringify({ name }) });
    S.groups = null;
    location.hash = `#/g/${encodeURIComponent(g.id)}`;
  } catch (e) { toast(e.message); }
}

/* home: all groups, like folders */
async function renderHome() {
  S.id = null; S.gid = null;
  const [jobs, groups] = await Promise.all([api("/api/jobs"), api("/api/groups")]);
  S.groups = groups;
  $("#app").innerHTML = `
    <div class="page-head"><h1>Project groups</h1>
      <div class="head-right"><button class="btn" id="group-new">＋ New group</button>
      <button class="btn btn-primary" data-new="">＋ New dub</button></div></div>
    <div class="folders">${groups.map((g) => {
      const gj = jobs.filter((j) => j.group === g.id);
      const thumbs = gj.filter((j) => j.has_thumb).slice(0, 4);
      const working = gj.filter((j) => j.status === "running").length;
      const needs = gj.filter((j) => NEEDS_YOU.includes(j.status)).length;
      return `
      <a class="folder card" data-id="${esc(g.id)}" href="#/g/${encodeURIComponent(g.id)}">
        <button class="btn btn-icon f-rename" title="Rename group">✎</button>
        <div class="cover cover-${Math.min(thumbs.length, 4)}">
          ${thumbs.length ? thumbs.map((j) => `<div style="background-image:url('/media/${encodeURIComponent(j.id)}/thumb.jpg')"></div>`).join("")
            : `<span class="folder-icon">📁</span>`}
        </div>
        <div class="folder-info">
          <h3>${esc(g.name)}</h3>
          <div class="meta">${gj.length} ${gj.length === 1 ? "video" : "videos"} · ${g.characters} ${g.characters === 1 ? "character" : "characters"}</div>
          ${working ? `<span class="badge b-running">${working} working</span>` : ""}
          ${needs ? `<span class="badge b-approval">${needs} ${needs === 1 ? "needs" : "need"} you</span>` : ""}
        </div>
      </a>`; }).join("")}
      <button class="folder folder-add" id="group-new2"><span>＋</span>New group</button>
    </div>`;
  $$("[data-new]").forEach((b) => b.addEventListener("click", () => openNew(b.dataset.new)));
  $("#group-new").addEventListener("click", newGroup);
  $("#group-new2").addEventListener("click", newGroup);
  $$(".f-rename").forEach((b) => b.addEventListener("click", (e) => {
    e.preventDefault(); e.stopPropagation();
    renameGroup(groups.find((g) => g.id === b.closest(".folder").dataset.id), renderHome);
  }));
  makeSortable($(".folders"), ".folder.card", (ids) =>
    api("/api/groups-order", { method: "PUT", body: JSON.stringify({ ids }) }));
  if (jobs.some((j) => j.status === "running"))
    S.poll = setInterval(() => !S.id && !S.gid && !S.dragging && !document.querySelector("dialog[open]") && renderHome(), 3000);
}

/* one group: its projects */
async function renderGroup(gid) {
  S.id = null; S.gid = gid;
  const [jobs, groups] = await Promise.all([api("/api/jobs"), api("/api/groups")]);
  S.groups = groups;
  const g = groups.find((x) => x.id === gid);
  if (!g) { location.hash = "#/"; return; }
  const gj = jobs.filter((j) => j.group === gid);
  $("#app").innerHTML = `
    <nav class="crumbs"><a href="#/">Project groups</a><span>›</span><b>${esc(g.name)}</b></nav>
    <div class="page-head">
      <div class="head-left"><h1>${esc(g.name)}</h1>
        <div class="group-chip">${gj.length} ${gj.length === 1 ? "video" : "videos"} · ${g.characters} ${g.characters === 1 ? "character" : "characters"} · characters and voices are shared by every video here</div></div>
      <div class="head-right">
        <button class="btn btn-ghost btn-sm" id="g-voices">Voices</button>
        <button class="btn btn-ghost btn-sm" id="g-rename">Rename</button>
        ${gj.length || groups.length === 1 ? "" : `<button class="btn btn-ghost btn-sm btn-del" id="g-delete">Delete group</button>`}
        <button class="btn btn-primary" id="g-new">＋ New dub</button>
      </div>
    </div>
    ${gj.length ? `<div class="projects">${gj.map(projectRow).join("")}</div>` : `
      <div class="empty">
        <h2>No videos in ${esc(g.name)} yet</h2>
        <p class="muted">Add a cutscene in its original language. Characters you set up here<br>are recognised automatically in every later video of this group.</p>
        <button class="btn btn-primary" id="g-new2">＋ New dub</button>
      </div>`}`;
  $("#g-new").addEventListener("click", () => openNew(gid));
  $("#g-new2")?.addEventListener("click", () => openNew(gid));
  $("#g-voices").addEventListener("click", () => openVoices(gid, g.name));
  $("#g-rename").addEventListener("click", () => renameGroup(g, () => renderGroup(gid)));
  $("#g-delete")?.addEventListener("click", async () => {
    const yes = await ask({ title: `Delete the group “${g.name}”?`, text: `Its ${g.characters} characters and voice settings are deleted too. This can’t be undone.`, ok: "Delete group", danger: true });
    if (!yes) return;
    try { await api(`/api/groups/${encodeURIComponent(gid)}`, { method: "DELETE" }); S.groups = null; toast("Group deleted"); location.hash = "#/"; }
    catch (e) { toast(e.message); }
  });
  $$(".project").forEach((el) => el.addEventListener("click", () => openProject(gj.find((j) => j.id === el.dataset.id))));
  $$(".p-rename").forEach((b) => b.addEventListener("click", (e) => {
    e.stopPropagation();
    renameProject(gj.find((j) => j.id === b.closest(".project").dataset.id), () => renderGroup(gid));
  }));
  if (gj.length > 1) makeSortable($(".projects"), ".project", (ids) =>
    api(`/api/groups/${encodeURIComponent(gid)}/order`, { method: "PUT", body: JSON.stringify({ ids }) }));
  if (gj.some((j) => j.status === "running"))
    S.poll = setInterval(() => S.gid === gid && !S.id && !S.dragging && !document.querySelector("dialog[open]") && renderGroup(gid), 3000);
}

function projectRow(j) {
  const attention = { needs_voices: "Choose voices to continue", needs_approval: "Approve credits to record the voices",
                      claude_limit: "Waiting for your Claude limit to reset",
                      needs_review: "Hindi script ready: review it, then record the voices" }[j.status];
  return `
    <div class="project" data-id="${esc(j.id)}">
      <div class="thumb" style="${j.has_thumb ? `background-image:url('/media/${encodeURIComponent(j.id)}/thumb.jpg')` : ""}"></div>
      <div>
        <h3>${esc(j.name)} <span class="kind-tag ${j.kind === "studio" ? "k-studio" : ""}" title="${j.kind === "studio" ? "You record the lines; ElevenLabs changes your voice into each character’s" : "Claude writes the Hindi script; ElevenLabs speaks it"}">${j.kind === "studio" ? "🎙 Studio dub" : "AI dub"}</span></h3>
        <div class="meta">${j.duration ? fmtTime(j.duration) + " · " : ""}${j.kind === "studio" ? `${j.recordings} recording${j.recordings === 1 ? "" : "s"} · ` : ""}${new Date((j.created || j.updated) * 1000).toLocaleDateString()}</div>
        ${j.status === "running" ? `<div class="msg">${esc(j.message)}</div><div class="progress"><div style="width:${Math.round(overallProgress(j) * 100)}%"></div></div>`
          : attention ? `<div class="msg">${attention}</div>` : ["error", "studio_error"].includes(j.status) ? `<div class="msg">${esc(j.message).slice(0, 140)}</div>` : ""}
      </div>
      <div class="row-end"><button class="btn btn-ghost btn-sm p-rename" title="Rename project">✎ Rename</button>${statusBadge(j)}</div>
    </div>`;
}

/* ------------------------------------------------------------------ new dub dialog */
let pickedFile = null;
async function openNew(gid = "") {
  pickedFile = null;
  $("#new-form").reset();
  const groups = S.groups || (S.groups = await api("/api/groups"));
  const sel = $("#group-input");
  sel.innerHTML = groups.map((g) => `<option value="${esc(g.id)}">${esc(g.name)}</option>`).join("") +
    `<option value="__new">＋ New group…</option>`;
  sel.value = gid || (groups[0] && groups[0].id) || "__new";
  $("#new-group-input").hidden = sel.value !== "__new";
  $("#drop").classList.remove("has");
  $("#drop-name").textContent = "The original-language video (MP4, MOV, MKV…)";
  $("#new-error").hidden = true;
  $("#upload-progress").hidden = true;
  $("#new-submit").disabled = false;
  setKind("tts");
  $("#new-dialog").showModal();
}
function setKind(kind) {
  $$("input[name=kind]").forEach((r) => (r.checked = r.value === kind));
  $$(".kind-opt").forEach((l) => l.classList.toggle("on", l.querySelector("input").value === kind));
  const studio = kind === "studio";
  $$(".tts-only").forEach((el) => (el.hidden = studio));
  $$(".studio-only").forEach((el) => (el.hidden = !studio));
  $("#new-submit").textContent = studio ? "Create and open Studio" : "Start dubbing";
  if (studio) setTimeout(() => $("#studio-name").focus(), 0);
}
$$("input[name=kind]").forEach((r) => r.addEventListener("change", () => setKind(r.value)));
function setPicked(f) {
  pickedFile = f;
  $("#drop").classList.add("has");
  $("#drop-name").textContent = `${f.name} · ${(f.size / 1e6).toFixed(0)} MB`;
}
$("#file-input").addEventListener("change", (e) => e.target.files[0] && setPicked(e.target.files[0]));
const drop = $("#drop");
drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
drop.addEventListener("dragleave", () => drop.classList.remove("over"));
drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("over"); e.dataTransfer.files[0] && setPicked(e.dataTransfer.files[0]); });
$("#new-cancel").addEventListener("click", () => $("#new-dialog").close());
$("#group-input").addEventListener("change", (e) => {
  $("#new-group-input").hidden = e.target.value !== "__new";
  if (e.target.value === "__new") $("#new-group-input").focus();
});
$("#new-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if ($("input[name=kind]:checked")?.value === "studio") {
    const title = $("#studio-name").value.trim();
    if (!title) { showNewError("Give the project a name."); return; }
    $("#new-submit").disabled = true;
    try {
      let group = $("#group-input").value;
      if (group === "__new") {
        const name = $("#new-group-input").value.trim();
        if (!name) throw new Error("Name the new group.");
        group = (await api("/api/groups", { method: "POST", body: JSON.stringify({ name }) })).id;
        S.groups = null;
      }
      const p = await api("/api/studio", { method: "POST", body: JSON.stringify({ title, group }) });
      location.href = `/studio#/p/${encodeURIComponent(p.id)}`;
    } catch (err) { showNewError(err.message); $("#new-submit").disabled = false; }
    return;
  }
  const path = $("#path-input").value.trim();
  if (!pickedFile && !path) { showNewError("Choose a video first."); return; }
  const fd = new FormData();
  if (pickedFile && !path) fd.append("file", pickedFile);
  fd.append("path", path);
  fd.append("context", $("#context-input").value);
  if ($("#group-input").value === "__new") {
    if (!$("#new-group-input").value.trim()) { showNewError("Name the new group."); return; }
    fd.append("new_group", $("#new-group-input").value.trim());
  } else fd.append("group", $("#group-input").value);
  fd.append("upload", $("#upload-input").checked ? "true" : "false");
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/jobs");
  const bar = $("#upload-progress");
  bar.hidden = !pickedFile || !!path;
  xhr.upload.onprogress = (ev) => { if (ev.lengthComputable) bar.firstElementChild.style.width = `${(ev.loaded / ev.total) * 100}%`; };
  xhr.onload = () => {
    if (xhr.status >= 300) { let m = xhr.statusText; try { m = JSON.parse(xhr.responseText).detail; } catch (_) {} showNewError(m); $("#new-submit").disabled = false; return; }
    const j = JSON.parse(xhr.responseText);
    $("#new-dialog").close();
    location.hash = `#/p/${encodeURIComponent(j.id)}`;
  };
  xhr.onerror = () => { showNewError("Upload failed."); $("#new-submit").disabled = false; };
  $("#new-submit").disabled = true;
  xhr.send(fd);
});
function showNewError(m) { const el = $("#new-error"); el.textContent = m; el.hidden = false; }

/* ------------------------------------------------------------------ project */
async function fetchJob() {
  S.job = await api(`/api/jobs/${encodeURIComponent(S.id)}`);
  return S.job;
}

async function renderProject(first = false) {
  let j;
  try { j = await fetchJob(); } catch (e) { $("#app").innerHTML = `<p class="error">${esc(e.message)}</p>`; return; }
  if (first) {
    if (!location.hash.includes("tab=")) S.tab = j.status === "needs_voices" ? (j.unresolved.length ? "script" : "cast") : ["needs_approval", "needs_review"].includes(j.status) ? "script" : "watch";
    $("#app").innerHTML = `
      <nav class="crumbs" id="p-crumbs"><a href="#/">Project groups</a><span>›</span><a id="p-crumb-group"></a></nav>
      <div class="page-head"><div class="head-left"><h1 id="p-title"></h1></div><div class="head-right"><div id="p-badge"></div><button class="btn btn-ghost btn-sm" id="p-rename">Rename</button><button class="btn btn-ghost btn-sm btn-del" id="p-del">Delete</button></div></div>
      <div class="steps" id="p-steps"></div>
      <div id="p-action"></div>
      <div class="tabs" id="p-tabs"></div>
      <div id="p-body"></div>`;
    S.sig = "";
    $("#p-del").addEventListener("click", openDelete);
    const doRename = () => renameProject(S.job, () => renderProject());
    $("#p-rename").addEventListener("click", doRename);
    $("#p-title").addEventListener("click", doRename);
    if (S.voicesGroup !== j.group) {
      S.voices = null;
      loadGroupVoices(j.group).then(() => S.tab === "cast" && renderCast()).catch(() => { S.voices = []; if (S.tab === "cast") renderCast(); });
    }
    api(`/api/groups/${encodeURIComponent(j.group)}/characters`).then((c) => (S.chars = c));
  }
  $("#p-title").textContent = j.name;
  const cg = $("#p-crumb-group"); cg.textContent = j.group_name; cg.href = `#/g/${encodeURIComponent(j.group)}`;
  $("#p-badge").innerHTML = statusBadge(j);
  renderSteps(j);
  renderAction(j);
  renderTabs(j);
  const sig = JSON.stringify([j.status, j.done_steps, j.has_output, j.segments.map((s) => [s.pieces.length, s.hindi, s.emotion, s.character, s.sync]), j.speakers.map((s) => [s.character, s.voice_id])]);
  renderBody(first || sig !== S.sig);
  S.sig = sig;
  clearInterval(S.poll);
  S.poll = setInterval(() => S.id === j.id && renderProject(), j.status === "running" ? 2000 : 8000);
  if (first || j.status !== "running") loadInfo();
}

function renderSteps(j) {
  const done = new Set(j.done_steps);
  $("#p-steps").innerHTML = STAGES.map((st, i) => {
    const isDone = st.steps.every((s) => done.has(s)) && !(st.key === "record" && j.status === "needs_approval");
    const current = j.status === "running" && st.steps.includes(j.step);
    const attention = (j.status === "needs_voices" && st.key === "cast") || (j.status === "needs_approval" && st.key === "record")
      || (j.status === "needs_review" && st.key === "script");
    const cls = attention ? "attention" : isDone ? "done" : current ? "current" : "";
    return `<div class="step ${cls}"><span class="dot">${isDone && !attention ? "✓" : attention ? "!" : i + 1}</span>${st.label}<span class="bar"></span></div>`;
  }).join("");
}

function renderAction(j) {
  const est = j.estimate || {};
  const stage = STAGES.find((s) => s.steps.includes(j.step));
  const changed = j.segments.filter((s) => s.changed).length;
  let html;
  if (j.status === "running") {
    html = action("a-running", `<div class="spinner"></div>`, stage ? stage.title : "Working",
      `${esc(j.message)}<div class="progress"><div style="width:${Math.round((j.progress || 0) * 100)}%"></div></div>`, "");
  } else if ((j.missing_voices || []).length && !j.unresolved.length) {
    html = action("a-attention", "🎭", `Choose a voice for ${esc(j.missing_voices.join(", "))}`,
      "You gave some lines to this character in the Script. Pick a Hindi voice for them in Cast.",
      `<button class="btn btn-primary" data-go="cast">Choose voices</button>`);
  } else if (j.status === "needs_voices") {
    const n = j.unresolved.length, mv = j.missing_voices || [];
    html = n
      ? action("a-attention", "🎭", `Check who says each line, then choose voices`,
          "1. In <b>Script</b>, listen to the lines and fix any line given to the wrong character. 2. In <b>Cast</b>, name each speaker and pick a Hindi voice.",
          `<button class="btn" data-go="script">1. Check the script</button><button class="btn btn-primary" data-go="cast">2. Choose voices</button>`)
      : mv.length ? action("a-attention", "🎭", `Choose a voice for ${esc(mv.join(", "))}`,
          "You gave some lines to this character in the Script. Pick a Hindi voice for them in Cast.",
          `<button class="btn btn-primary" data-go="cast">Choose voices</button>`)
      : action("a-attention", "🎭", "All voices chosen", "Continue to write the Hindi script and record it.",
          `<button class="btn btn-primary" data-run="0">Continue</button>`);
  } else if (j.status === "needs_approval") {
    const left = S.info.credits_left != null ? ` You have ${fmtNum(S.info.credits_left)}.` : "";
    html = action("a-attention", "🎙", `Ready to record ${est.new_lines ?? ""} Hindi lines`,
      `This uses up to <b>${fmtNum(est.credits)}</b> ElevenLabs credits.${left} You can check the script first.`,
      `<button class="btn" data-go="script">Review script</button><button class="btn btn-primary" data-run="1">Approve &amp; record</button>`);
  } else if (j.status === "error") {
    html = action("a-error", "⚠", "Something went wrong", esc(j.message),
      `<button class="btn" data-go="log">Show details</button><button class="btn btn-primary" data-run="0">Try again</button>`);
  } else if (j.status === "needs_review") {
    const left = S.info.credits_left != null ? ` You have ${fmtNum(S.info.credits_left)}.` : "";
    html = action("a-attention", "📝", "Check the Hindi script before recording",
      `Read the lines below. Fix any dialogue or emotion that’s wrong, then record. Editing is free; nothing has been recorded yet. Recording ${est.new_lines ?? ""} lines uses about <b>${fmtNum(est.credits)}</b> credits.${left}`,
      `<button class="btn btn-primary" data-run="1">Looks good: record voices</button>`);
  } else if (j.status === "claude_limit") {
    html = action("a-attention", "⏳", "Paused: your Claude usage limit is used up",
      "Your Claude plan resets every few hours. Everything done so far is saved. Click Try again after it resets. No API credits are used.",
      `<button class="btn btn-primary" data-run="0">Try again</button>`);
  } else if (j.status === "stopped") {
    html = action("a-error", "⏸", "Stopped", "The app was closed while this was running.",
      `<button class="btn btn-primary" data-run="0">Resume</button>`);
  } else if (j.status === "done" && (j.pending_changes || changed)) {
    html = action("a-attention", "✎", `${changed || "Some"} ${changed === 1 ? "line" : "lines"} changed`,
      "Re-record only the changed lines and rebuild the video. Everything else is reused for free.",
      `<button class="btn btn-primary" data-run="0">Apply changes</button>`);
  } else if (j.status === "done") {
    const yt = (j.youtube_id ? `<a class="btn" href="https://youtu.be/${esc(j.youtube_id)}" target="_blank">Open on YouTube</a>
        <button class="btn" id="yt-btn">Upload again</button>` : `<button class="btn" id="yt-btn">Upload to YouTube</button>`);
    const ch = S.info.youtube_connected
      ? `<div class="yt-line">YouTube: uploads go to <b>${esc(S.info.youtube_channel?.title || "the channel you signed in with")}</b> · <a id="yt-switch">Switch channel</a></div>`
      : (S.info.youtube_configured ? `<div class="yt-line">YouTube: not connected yet. You’ll pick the channel when you upload.</div>` : "");
    html = action("a-done", "✓", "Your Hindi dub is ready",
      `${fmtNum(j.credits_spent)} credits used. Watch it below, fix any line in the Script tab, then export.${ch}`,
      `${yt}<a class="btn btn-primary" href="/media/${encodeURIComponent(j.id)}/video/dubbed" download="${esc(j.name)}_hindi.mp4">Download MP4</a>`);
  } else {
    html = action("a-running", `<div class="spinner"></div>`, "Starting", "", "");
  }
  $("#p-action").innerHTML = html;
  $$("#p-action [data-go]").forEach((b) => b.addEventListener("click", () => setTab(b.dataset.go)));
  $$("#p-action [data-run]").forEach((b) => b.addEventListener("click", () => runJob(b.dataset.run === "1")));
  $("#yt-switch")?.addEventListener("click", async () => {
    const yes = await ask({ title: "Switch YouTube channel?", text: "dubbit forgets the current sign-in. A new tab opens where you pick the Google account and channel to upload to. Videos already uploaded stay where they are.", ok: "Switch channel" });
    if (!yes) return;
    try {
      await api("/api/youtube/disconnect", { method: "POST" });
      window.open("/youtube/connect", "_blank");
      toast("Pick the channel in the new tab, then come back here.", 5000);
      await loadInfo(); renderAction(S.job);
      const again = () => loadInfo().then(() => { renderAction(S.job); if (!S.info.youtube_connected && S.id) setTimeout(again, 4000); });
      setTimeout(again, 4000);
    } catch (e) { toast(e.message); }
  });
  $("#yt-btn")?.addEventListener("click", async () => {
    if (!S.info.youtube_configured) { toast("Add your Google OAuth client file at secrets/client_secret.json first (see README).", 5000); return; }
    if (!S.info.youtube_connected) {
      // sign in as a tab of this same window (works in incognito); Google sends you back and the upload starts
      window.open(`/youtube/connect?job=${encodeURIComponent(S.id)}`, "_blank");
      toast("Sign in to YouTube in the new tab. The upload starts right after.", 5000);
      setTimeout(loadInfo, 15000);
      return;
    }
    const chName = S.info.youtube_channel?.title || "the channel you signed in with";
    const yes = await ask({ title: `Upload to ${chName}?`, text: "The video is uploaded as private, with a Hindi title and description. Wrong channel? Cancel and use “Switch channel”.", ok: "Upload" });
    if (!yes) return;
    try {
      await api(`/api/jobs/${encodeURIComponent(S.id)}/youtube`, { method: "POST" });
      toast("Uploading to YouTube… progress is in the Log tab");
    } catch (err) {
      if (/Connect your YouTube/.test(err.message)) {
        S.info.youtube_connected = false;
        window.open(`/youtube/connect?job=${encodeURIComponent(S.id)}`, "_blank");
        toast("Sign in to YouTube in the new tab. The upload starts right after.", 5000);
      } else toast(err.message, 5000);
    }
  });
}
function action(cls, icon, title, text, buttons) {
  return `<div class="action ${cls}"><div class="icon">${icon}</div>
    <div class="body"><h3>${title}</h3><p>${text}</p></div><div class="buttons">${buttons}</div></div>`;
}

async function runJob(approve) {
  try {
    await api(`/api/jobs/${encodeURIComponent(S.id)}/run`, { method: "POST", body: JSON.stringify({ approve }) });
    setTimeout(() => renderProject(), 400);
  } catch (e) { toast(e.message); }
}

function renderTabs(j) {
  const changed = j.segments.filter((s) => s.changed && j.has_output).length;
  const tabs = [["watch", "Watch"], ["script", "Script", changed], ["cast", "Cast", j.unresolved.length + (j.missing_voices || []).length], ["log", "Log"]];
  $("#p-tabs").innerHTML = tabs.map(([k, label, n]) =>
    `<button class="tab ${S.tab === k ? "active" : ""}" data-tab="${k}">${label}${n ? `<span class="count">${n}</span>` : ""}</button>`).join("");
  $$("#p-tabs .tab").forEach((b) => b.addEventListener("click", () => setTab(b.dataset.tab)));
}
function setTab(t) {
  stopAudio();
  S.tab = t;
  history.replaceState(null, "", `#/p/${encodeURIComponent(S.id)}?tab=${t}`);
  renderTabs(S.job);
  renderBody(true);
}

function renderBody(changed) {
  const body = $("#p-body");
  const editing = body.contains(document.activeElement) && /INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName);
  if (S.tab === "log") { renderLog(); return; }
  if (!changed || editing || $(".emo-picker")) return;
  if (S.tab === "cast" && $("#cast-save") && S.castDirty && S.castDirty()) return;
  if (S.tab === "watch") renderWatch();
  else if (S.tab === "cast") renderCast();
  else if (S.tab === "script") renderScript();
}

/* ------------------------------------------------------------------ voices of a group */
async function loadGroupVoices(gid, refresh = false) {
  S.voices = await api(`/api/groups/${encodeURIComponent(gid)}/voices${refresh ? "?refresh=true" : ""}`);
  S.voicesGroup = gid;
  return S.voices;
}
// rebuild every dropdown from the group's list, keeping each one's (unsaved) choice
function syncVoiceOptions() {
  $$(".c-voice").forEach((sel) => {
    const cur = sel.value;
    const keep = [...sel.options].find((o) => o.value === cur);
    const opt = (id, label) => `<option value="${esc(id)}">${esc(label)}</option>`;
    const cast = S.voices.filter(inCast), rest = S.voices.filter((v) => !inCast(v));
    const missing = cur && !S.voices.some((v) => v.voice_id === cur) ? opt(cur, keep ? keep.textContent : cur) : "";
    sel.innerHTML = `<option value="">Choose a Hindi voice…</option>${missing}` +
      (cast.length ? `<optgroup label="Cast">${cast.map((v) => opt(v.voice_id, voiceLabel(v))).join("")}</optgroup>` : "") +
      `<optgroup label="${cast.length ? "All voices" : "Voices"}">${rest.map((v) => opt(v.voice_id, voiceLabel(v))).join("")}</optgroup>`;
    sel.value = cur;
  });
}

/* voice manager: rename / remove voices for one group */
const VM = { gid: null, tab: "cast" };
// "in the cast" = you gave the voice a name in this group, or a character uses it
const inCast = (v) => !v.hidden && (v.renamed || (v.used_by || []).length > 0);
// the name a cast voice goes by: your name for it, else the character(s) using it
const castName = (v) => v.renamed ? v.name : ((v.used_by || []).join(" / ") || v.name);
async function openVoices(gid, name, tab = null) {
  stopAudio();
  VM.gid = gid; VM.name = name;
  $("#vm-title").textContent = `Voices for ${name}`;
  $("#vm-q").value = ""; $("#vm-hidden").checked = false;
  $("#vm-list").innerHTML = `<p class="muted">Loading…</p>`;
  VM.tab = tab;
  $("#voices-dialog").showModal();
  await loadVM();
}
async function loadVM() {
  try { VM.all = await api(`/api/groups/${encodeURIComponent(VM.gid)}/voices?all=true`); }
  catch (e) { $("#vm-list").innerHTML = `<p class="error">${esc(e.message)}</p>`; return; }
  if (!VM.tab) VM.tab = VM.all.some(inCast) ? "cast" : "all";
  drawVM();
}
function drawVM() {
  const cast = VM.tab === "cast";
  $$("#voices-dialog [data-vmtab]").forEach((b) => b.classList.toggle("active", b.dataset.vmtab === VM.tab));
  $("#vm-n-cast").textContent = VM.all.filter(inCast).length;
  $("#vm-n-all").textContent = VM.all.filter((v) => !v.hidden).length;
  $("#vm-hidden-wrap").hidden = cast;
  const q = $("#vm-q").value.trim().toLowerCase(), showHidden = !cast && $("#vm-hidden").checked;
  const nHidden = VM.all.filter((v) => v.hidden).length;
  $("#vm-hidden-n").textContent = nHidden ? `(${nHidden})` : "";
  const rows = VM.all.filter((v) => (cast ? inCast(v) : (showHidden || !v.hidden)) &&
    (!q || `${v.name} ${v.original_name} ${(v.used_by || []).join(" ")} ${JSON.stringify(v.labels || {})}`.toLowerCase().includes(q)));
  const orig = (v) => v.original_name.split(" - ")[0];
  $("#vm-list").innerHTML = rows.map((v) => {
    const l = v.labels || {};
    const tags = [l.gender, l.age && String(l.age).replace("_", " "), l.accent].filter(Boolean).join(" · ");
    const used = v.used_by.length ? `<span class="used">Used by ${esc(v.used_by.join(", "))}</span>` : "";
    const locked = v.used_by.length ? `disabled title="Give ${esc(v.used_by.join(", "))} another voice first"` : "";
    let main, action;
    if (cast) {
      // the cast: edit the character name; the ElevenLabs voice is shown underneath
      main = `<input type="text" class="vm-name" value="${esc(castName(v))}" placeholder="Character name, e.g. Trevor">
        <div class="tags">Voice: ${esc(orig(v))}${tags ? ` · ${esc(tags)}` : ""} ${used}</div>`;
      action = v.renamed ? `<button class="btn btn-sm btn-ghost vm-uncast" ${locked}>Remove from cast</button>` : "";
    } else {
      main = `<div class="vm-title">${esc(orig(v))}${inCast(v) ? ` <span class="incast">In cast${v.renamed ? ` as ${esc(v.name)}` : ""}</span>` : ""}</div>
        <div class="tags">${esc(tags)} ${used}</div>`;
      action = v.hidden ? `<button class="btn btn-sm vm-restore">Restore</button>`
        : `${inCast(v) ? "" : `<button class="btn btn-sm vm-addcast">＋ Add to cast</button>`}
           <button class="btn btn-sm btn-ghost btn-del vm-remove" ${locked}>Remove</button>`;
    }
    return `
    <div class="vm-row ${v.hidden ? "is-hidden" : ""}" data-id="${esc(v.voice_id)}">
      <button class="btn btn-icon vm-play" title="Listen" ${v.preview_url ? "" : "disabled"}>▶</button>
      <div>${main}</div>
      <div class="vm-actions">${action}</div>
    </div>`; }).join("") || (cast && !q
      ? `<div class="vm-empty"><p><b>No cast yet.</b></p><p class="muted">Go to <b>All voices</b>, listen, and click <b>＋ Add to cast</b> to give a voice a character’s name, e.g. “Michael”.</p></div>`
      : `<p class="muted">No voices match.</p>`);
}
async function setGroupVoice(id, body) {
  await api(`/api/groups/${encodeURIComponent(VM.gid)}/voices/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(body) });
  await loadVM();
}
$("#vm-list").addEventListener("click", async (e) => {
  const row = e.target.closest(".vm-row"); if (!row) return;
  const v = VM.all.find((x) => x.voice_id === row.dataset.id);
  try {
    if (e.target.closest(".vm-play")) return playUrl(v.preview_url, e.target.closest(".vm-play"));
    if (e.target.closest(".vm-remove")) { stopAudio(); await setGroupVoice(v.voice_id, { hidden: true }); toast(`${v.name} removed from this group`); }
    if (e.target.closest(".vm-restore")) { await setGroupVoice(v.voice_id, { hidden: false }); toast(`${v.name} is back`); }
    if (e.target.closest(".vm-uncast")) { await setGroupVoice(v.voice_id, { name: "" }); toast(`${v.original_name.split(" - ")[0]} moved back to All voices`); }
    if (e.target.closest(".vm-addcast")) {
      stopAudio();
      const name = await ask({ title: "Add to cast", text: `Which character will ${v.original_name.split(" - ")[0]} play? This name shows in this group’s voice lists.`, value: "", ok: "Add to cast" });
      if (!name || !name.trim()) return;
      await setGroupVoice(v.voice_id, { name: name.trim() });
      toast(`${name.trim()} added to the cast`);
    }
  } catch (err) { toast(err.message, 5000); }
});
$("#vm-list").addEventListener("change", async (e) => {
  if (!e.target.classList.contains("vm-name")) return;
  const id = e.target.closest(".vm-row").dataset.id;
  const v = VM.all.find((x) => x.voice_id === id);
  const name = e.target.value.trim();
  if (name === castName(v)) return;
  if (!name) { e.target.value = v.name; return; }
  try { await setGroupVoice(id, { name: name === v.original_name ? "" : name }); toast("Renamed"); }
  catch (err) { toast(err.message); }
});
$("#vm-list").addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target.classList.contains("vm-name")) e.target.blur(); });
$("#vm-q").addEventListener("input", drawVM);
$$("#voices-dialog [data-vmtab]").forEach((b) => b.addEventListener("click", () => { stopAudio(); VM.tab = b.dataset.vmtab; drawVM(); }));
$("#vm-hidden").addEventListener("change", drawVM);
$("#vm-find").addEventListener("click", () => { $("#voices-dialog").close(); openLibrary(VM.gid, true, VM.name); });
$("#vm-close").addEventListener("click", () => $("#voices-dialog").close());
$("#voices-dialog").addEventListener("close", async () => {
  stopAudio();
  if (EMBED) return embedClosed();
  if (S.job && S.job.group === VM.gid) { await loadGroupVoices(VM.gid); syncVoiceOptions(); }
  refreshList();
});

/* small input / confirm box (instead of the browser's prompt) */
function ask({ title, text = "", value = null, ok = "OK", danger = false }) {
  return new Promise((resolve) => {
    $("#ask-title").textContent = title; $("#ask-text").textContent = text;
    $("#ask-text").hidden = !text;
    const inp = $("#ask-input"); inp.hidden = value === null; inp.value = value ?? "";
    $("#ask-error").hidden = true;
    const okb = $("#ask-ok"); okb.textContent = ok; okb.className = `btn ${danger ? "btn-danger" : "btn-primary"}`;
    const d = $("#ask-dialog");
    const done = (v) => { d.close(); resolve(v); };
    $("#ask-form").onsubmit = (e) => { e.preventDefault(); if (value !== null && !inp.value.trim()) return; done(value === null ? true : inp.value.trim()); };
    $("#ask-cancel").onclick = () => done(null);
    d.oncancel = () => resolve(null);
    d.showModal();
    if (value !== null) { inp.focus(); inp.select(); }
  });
}

/* ------------------------------------------------------------------ voice library */
const LIB = { page: 0, t: null, gid: null, back: false, changed: false };
// gid: the group whose cast "Add to cast" fills; back: opened from the Voices window
function openLibrary(gid = S.job?.group, back = false, gname = "") {
  stopAudio();
  LIB.gid = gid || null; LIB.back = back; LIB.changed = false;
  $("#lib-back").hidden = !back;
  LIB.gname = gname || S.groups?.find?.((x) => x.id === LIB.gid)?.name || S.job?.group_name || "";
  $("#lib-title").textContent = LIB.gname ? `Find more voices for ${LIB.gname}` : "Find more voices";
  $("#lib-dialog").showModal();
  loadLibrary(true);
}
function libAction(v) {
  if (v.cast_name) return `<span class="incast">In cast as ${esc(v.cast_name)}</span>`;
  const data = `data-owner="${esc(v.public_owner_id)}" data-id="${esc(v.voice_id)}" data-name="${esc(v.name)}"`;
  const cast = LIB.gid ? `<button class="btn btn-sm btn-primary l-cast" ${data}>＋ Add to cast</button>` : "";
  const list = v.added ? `<button class="btn btn-sm btn-added" disabled>✓ In your list</button>`
    : `<button class="btn btn-sm btn-ghost l-add" ${data} title="Add to your voice list without naming it">Just add</button>`;
  return cast + list;
}
async function loadLibrary(reset) {
  if (reset) { LIB.page = 0; $("#lib-list").innerHTML = `<p class="muted">Loading…</p>`; }
  const q = new URLSearchParams({ search: $("#lib-q").value.trim(), language: $("#lib-lang").value,
    gender: $("#lib-gender").value, age: $("#lib-age").value, page: LIB.page, group: LIB.gid || "" });
  try {
    const d = await api(`/api/library?${q}`);
    const html = d.voices.map((v) => `
      <div class="lib-row">
        <button class="btn btn-icon l-play" data-url="${esc(v.preview_url || "")}" title="Listen">▶</button>
        <div>
          <div class="nm">${esc(v.name)}</div>
          <div class="tags">${esc([v.gender, v.age && v.age.replace("_", " "), v.accent, v.language].filter(Boolean).join(" · "))}${v.users ? ` · used by ${fmtNum(v.users)}` : ""}</div>
          <div class="desc">${esc(v.description)}</div>
        </div>
        <div class="lib-actions">${libAction(v)}</div>
      </div>`).join("");
    if (reset) $("#lib-list").innerHTML = html || `<p class="muted">No voices match. Try another search.</p>`;
    else $("#lib-list").insertAdjacentHTML("beforeend", html);
    $("#lib-more").hidden = !d.has_more;
  } catch (e) { $("#lib-list").innerHTML = `<p class="error">${esc(e.message)}</p>`; }
}
$("#lib-list").addEventListener("click", async (e) => {
  const play = e.target.closest(".l-play");
  if (play) { if (play.dataset.url) playUrl(play.dataset.url, play); return; }
  const add = e.target.closest(".l-add, .l-cast");
  if (!add) return;
  const short = add.dataset.name.split(" - ")[0];
  let character = "";
  if (add.classList.contains("l-cast")) {
    stopAudio();
    character = await ask({ title: "Add to cast", text: `Which character will ${short} play? This is the name you’ll see in this group’s voice lists.`, value: "", ok: "Add to cast" });
    if (!character) return;
  }
  const box = add.closest(".lib-actions"), before = box.innerHTML;
  box.innerHTML = `<span class="muted small">Adding…</span>`;
  try {
    const v = await api("/api/library/add", { method: "POST",
      body: JSON.stringify({ public_owner_id: add.dataset.owner, voice_id: add.dataset.id, name: add.dataset.name,
                             group: character ? LIB.gid : "", character }) });
    LIB.changed = true;
    if (S.job) { await loadGroupVoices(S.job.group); syncVoiceOptions(); }
    box.innerHTML = character ? `<span class="incast">In cast as ${esc(character)}</span>`
      : `<button class="btn btn-sm btn-added" disabled>✓ In your list</button>`;
    toast(character ? `${short} added to the cast as ${character}` : `${v.name || short} added to your voice list`);
  } catch (err) { toast(err.message, 5000); box.innerHTML = before; }
});
$("#lib-q").addEventListener("input", () => { clearTimeout(LIB.t); LIB.t = setTimeout(() => loadLibrary(true), 400); });
["#lib-lang", "#lib-gender", "#lib-age"].forEach((s) => $(s).addEventListener("change", () => loadLibrary(true)));
$("#lib-more").addEventListener("click", () => { LIB.page += 1; loadLibrary(false); });
$("#lib-close").addEventListener("click", () => { stopAudio(); $("#lib-dialog").close(); });
$("#lib-back").addEventListener("click", () => {
  stopAudio(); $("#lib-dialog").close();
  openVoices(LIB.gid, LIB.gname || "this group", LIB.changed ? "cast" : null);
});
$("#lib-dialog").addEventListener("close", () => { stopAudio(); if (EMBED) embedClosed(); });

/* ------------------------------------------------------------------ delete */
function openDelete() {
  const j = S.job;
  $("#del-text").innerHTML = `<b>${esc(j.name)}</b> will be removed from dubbit. This can’t be undone.`;
  $("#del-error").hidden = true;
  $("#del-confirm").disabled = j.status === "running";
  if (j.status === "running") { $("#del-error").textContent = "It’s still working. Wait for it to pause or finish."; $("#del-error").hidden = false; }
  $("#del-dialog").showModal();
}
$("#del-cancel").addEventListener("click", () => $("#del-dialog").close());
$("#del-confirm").addEventListener("click", async () => {
  $("#del-confirm").disabled = true;
  try {
    await api(`/api/jobs/${encodeURIComponent(S.id)}`, { method: "DELETE" });
    $("#del-dialog").close();
    toast("Project deleted");
    location.hash = `#/g/${encodeURIComponent(S.job.group)}`;
  } catch (e) {
    $("#del-error").textContent = e.message; $("#del-error").hidden = false;
    $("#del-confirm").disabled = false;
  }
});

/* ------------------------------------------------------------------ watch */
function renderWatch() {
  const j = S.job;
  const id = encodeURIComponent(j.id);
  const mode = j.has_output ? S.videoMode : "original";
  const old = $("#vid");
  const t = old ? old.currentTime : 0;
  $("#p-body").innerHTML = `
    <div class="player"><video id="vid" controls preload="metadata" ${j.has_thumb ? `poster="/media/${id}/thumb.jpg"` : ""} src="/media/${id}/video/${mode}#t=${t}"></video></div>
    <div class="player-bar">
      <div class="seg-ctrl">
        <button data-mode="dubbed" class="${mode === "dubbed" ? "on" : ""}" ${j.has_output ? "" : "disabled"}>Hindi</button>
        <button data-mode="original" class="${mode === "original" ? "on" : ""}">Original</button>
      </div>
      <span class="muted small">${j.has_output ? "Switch while playing to compare." : "The Hindi version appears here when it’s ready."}</span>
    </div>
    <div class="card caption" id="caption"><span class="muted small">Play the video to follow the dialogue.</span></div>
    <div class="card timeline">
      <div class="tl-track" id="tl"></div>
      <div class="tl-legend">
        <span><i style="background:#c9c7bf"></i>Actor’s mouth moving</span>
        <span><i style="background:var(--accent)"></i>Hindi voice (colour = character)</span>
        <span><i style="background:repeating-linear-gradient(45deg,#bbb 0 3px,transparent 3px 6px)"></i>Original sound kept</span>
        <span>· Click to jump · shows 20 seconds around the playhead</span>
      </div>
    </div>`;
  const v = $("#vid");
  $$(".seg-ctrl button").forEach((b) => b.addEventListener("click", () => {
    if (b.disabled) return;
    const playing = !v.paused, time = v.currentTime;
    S.videoMode = b.dataset.mode;
    v.src = `/media/${id}/video/${S.videoMode}`;
    v.currentTime = time;
    if (playing) v.play();
    $$(".seg-ctrl button").forEach((x) => x.classList.toggle("on", x === b));
  }));
  v.addEventListener("timeupdate", () => drawTimeline(v.currentTime));
  v.addEventListener("seeked", () => drawTimeline(v.currentTime));
  $("#tl").addEventListener("click", (e) => {
    const r = e.currentTarget.getBoundingClientRect();
    const [a] = tlWindow(v.currentTime);
    v.currentTime = a + ((e.clientX - r.left) / r.width) * 20;
  });
  drawTimeline(t);
}
function tlWindow(t) { const a = Math.max(0, t - 6); return [a, a + 20]; }
function drawTimeline(t) {
  const tl = $("#tl"); if (!tl) return;
  const [a, b] = tlWindow(t);
  const pct = (x) => `${((x - a) / (b - a)) * 100}%`;
  const w = (x, y) => `${(Math.max(0, Math.min(y, b) - Math.max(x, a)) / (b - a)) * 100}%`;
  let html = "";
  let cur = null;
  for (const s of S.job.segments) {
    if (s.end < a || s.start > b) continue;
    if (t >= s.start - 0.05 && t <= s.end + 0.4) cur = s;
    if (s.kind === "effort" || s.character === S.info.keep_original) {
      html += `<div class="tl-effort" style="left:${pct(Math.max(s.start, a))};width:${w(s.start, s.end)}" title="${esc(s.text)}"></div>`;
      continue;
    }
    for (const p of s.phrases) html += `<div class="tl-mouth" style="left:${pct(Math.max(p.start, a))};width:${w(p.start, p.end)}" title="${esc(p.text)}"></div>`;
    for (const p of s.pieces) html += `<div class="tl-dub" style="left:${pct(Math.max(p.start, a))};width:${w(p.start, p.start + p.dur)};background:${colorFor(s.character)}" title="${esc(s.character)}"></div>`;
  }
  html += `<div class="tl-head" style="left:${pct(t)}"></div>`;
  tl.innerHTML = html;
  const cap = $("#caption");
  if (cur && cap.dataset.sid !== String(cur.id)) {
    cap.dataset.sid = cur.id;
    cap.innerHTML = `<div class="who" style="color:${colorFor(cur.character)}">${esc(cur.character || cur.speaker)}${cur.emotion.length ? ` · <span class="muted">${esc(cur.emotion.join(", "))}</span>` : ""}</div>
      <div class="hi">${esc(cur.hindi || (cur.kind === "effort" ? "(original sound)" : ""))}</div><div class="en">${esc(cur.text)}</div>`;
  }
}

/* ------------------------------------------------------------------ cast */
// dropdown options: the group's cast first, then every other voice
function voiceOptions(voices, selected) {
  const opt = (v) => `<option value="${esc(v.voice_id)}" ${v.voice_id === selected ? "selected" : ""}>${esc(voiceLabel(v))}</option>`;
  const cast = voices.filter(inCast), rest = voices.filter((v) => !inCast(v));
  if (!cast.length) return rest.map(opt).join("");
  return `<optgroup label="Cast">${cast.map(opt).join("")}</optgroup><optgroup label="All voices">${rest.map(opt).join("")}</optgroup>`;
}
function voiceLabel(v) {
  const l = v.labels || {};
  const bits = [l.gender, l.age && String(l.age).replace("_", " "), l.accent].filter(Boolean).join(", ");
  const name = inCast(v) ? `${castName(v)} (${v.original_name.split(" - ")[0]})` : v.name.split(" - ")[0];
  return `${name}${bits ? ` — ${bits}` : ""}`;
}
function renderCast() {
  const j = S.job;
  const KEEP = S.info.keep_original || "ORIGINAL";
  const spk = j.speakers.filter((s) => s.lines);
  if (!spk.length) { $("#p-body").innerHTML = `<p class="muted">Speakers appear here once the dialogue has been transcribed.</p>`; return; }
  if (!S.voices) { $("#p-body").innerHTML = `<p class="muted">Loading your ElevenLabs voices…</p>`; return; }
  const voices = [...S.voices];
  // a voice used before but no longer in your list still shows as selected
  for (const s of spk) if (s.voice_id && !voices.some((v) => v.voice_id === s.voice_id))
    voices.push({ voice_id: s.voice_id, name: s.voice_name || "Voice not in your list", labels: {} });
  $("#p-body").innerHTML = `
    <datalist id="char-list">${S.chars.map((c) => `<option value="${esc(c.name)}">`).join("")}</datalist>
    <div class="cast-bar">
      <span class="small muted" id="cast-status">Pick a character name and a Hindi voice for each speaker.</span>
      <span class="spacer"></span>
      <button class="btn btn-ghost" id="voices-refresh" title="Load voices you added on elevenlabs.io">↻ Refresh</button>
      <button class="btn" id="voices-manage" title="Rename or remove voices for this group">Manage voices</button>
      <button class="btn" id="voices-find">＋ Find more voices</button>
      <button class="btn btn-primary" id="cast-save" disabled>Save changes</button>
    </div>
    <div class="cast-grid">${(j.missing_voices || []).map((name) => `
      <div class="card cast needs" data-char="${esc(name)}">
        <div class="cast-head">
          <div class="avatar" style="background:${colorFor(name)}">${esc(initials(name))}</div>
          <div class="name"><b>${esc(name)}</b></div>
        </div>
        <div class="small muted">${((n) => `${n} ${n === 1 ? "line" : "lines"}`)(j.segments.filter((x) => x.character === name).length)} you gave to ${esc(name)} in the Script · <span class="tag-new">Needs a voice</span></div>
        <div class="row">
          <select class="c-voice"><option value="">Choose a Hindi voice…</option>${voiceOptions(voices, "")}</select>
          <button class="btn btn-icon c-preview" title="Preview voice">▶</button>
        </div>
        <div class="cast-foot"><span class="small muted">Saved to this group, like any character</span><span class="small c-dirty" hidden>Changed</span></div>
      </div>`).join("")}${spk.map((s) => {
      const keep = s.character === KEEP;
      const needs = j.unresolved.includes(s.id);
      const tag = s.auto ? `<span class="tag-ok">✓ Recognised · ${Math.round((s.score || 0) * 100)}% voice match</span>`
        : s.character && !needs ? `<span class="tag-ok">✓ Set</span>` : `<span class="tag-new">New speaker</span>`;
      return `
      <div class="card cast ${needs ? "needs" : ""}" data-spk="${esc(s.id)}">
        <div class="cast-head">
          <div class="avatar" style="background:${colorFor(s.character || s.id)}">${esc(initials(keep ? "–" : s.character || "?"))}</div>
          <div class="name"><input type="text" class="c-name" list="char-list" placeholder="Who is this? e.g. Franklin" value="${esc(keep ? "" : s.character || s.suggestion || "")}" ${keep ? "disabled" : ""}></div>
          <button class="btn btn-icon c-hear" title="Hear this speaker">▶</button>
        </div>
        <div class="small muted">${s.lines} lines · ${Math.round(s.seconds)}s of dialogue · ${tag}</div>
        <div class="quote">“${esc(s.example)}”</div>
        <div class="row">
          <select class="c-voice" ${keep ? "disabled" : ""}>
            <option value="">Choose a Hindi voice…</option>
            ${voiceOptions(voices, s.voice_id)}
          </select>
          <button class="btn btn-icon c-preview" title="Preview voice">▶</button>
        </div>
        <div class="cast-foot">
          <label class="check small"><input type="checkbox" class="c-keep" ${keep ? "checked" : ""}> Don’t dub — keep original voice</label>
          <span class="small c-dirty" hidden>Changed</span>
        </div>
      </div>`; }).join("")}</div>`;

  const charCards = $$(".cast[data-char]").map((card) => {
    const voice = $(".c-voice", card);
    voice.addEventListener("change", () => { stopAudio(); updateCastBar(); });
    $(".c-preview", card).addEventListener("click", (e) => {
      const v = (S.voices || []).find((x) => x.voice_id === voice.value);
      if (v && v.preview_url) playUrl(v.preview_url, e.currentTarget); else toast("Choose a voice to preview it");
    });
    return { card, charName: card.dataset.char, value: () => ({ voice_id: voice.value }), dirty: () => !!voice.value };
  });
  const cards = $$(".cast[data-spk]").map((card) => {
    const spkId = card.dataset.spk;
    const s = j.speakers.find((x) => x.id === spkId);
    const name = $(".c-name", card), voice = $(".c-voice", card), keep = $(".c-keep", card);
    const value = () => ({ character: keep.checked ? KEEP : name.value.trim(), voice_id: keep.checked ? null : voice.value || null });
    const saved = { character: s.character || "", voice_id: s.character === KEEP ? null : s.voice_id || null };
    const c = { spkId, card, name, value,
      dirty: () => { const v = value(); return v.character !== saved.character || v.voice_id !== saved.voice_id; } };
    name.addEventListener("input", () => {
      const known = S.chars.find((x) => x.name.toLowerCase() === name.value.trim().toLowerCase());
      if (known && known.voice_id) voice.value = known.voice_id;
      updateCastBar();
    });
    voice.addEventListener("change", () => { stopAudio(); updateCastBar(); });
    keep.addEventListener("change", () => { name.disabled = voice.disabled = keep.checked; stopAudio(); updateCastBar(); });
    $(".c-hear", card).addEventListener("click", (e) => playUrl(`/media/${encodeURIComponent(j.id)}/speaker/${encodeURIComponent(spkId)}.mp3`, e.currentTarget));
    $(".c-preview", card).addEventListener("click", (e) => {
      const v = (S.voices || []).find((x) => x.voice_id === voice.value);
      if (v && v.preview_url) playUrl(v.preview_url, e.currentTarget); else toast("Choose a voice to preview it");
    });
    // a new speaker the app recognised by name: prefill that character's voice
    if (!s.character && s.suggestion && !s.voice_id) {
      const known = S.chars.find((x) => x.name === s.suggestion);
      if (known) voice.value = known.voice_id || "";
    }
    return c;
  });
  S.castDirty = () => cards.some((c) => c.dirty()) || charCards.some((c) => c.dirty());

  function updateCastBar() {
    const changed = [...charCards, ...cards].filter((c) => c.dirty());
    [...charCards, ...cards].forEach((c) => { $(".c-dirty", c.card).hidden = !c.dirty(); c.card.classList.toggle("edited", c.dirty()); });
    $("#cast-save").disabled = !changed.length;
    $("#cast-status").textContent = changed.length
      ? `${changed.length} ${changed.length === 1 ? "change" : "changes"}. Not saved yet.`
      : "Pick a character name and a Hindi voice for each speaker.";
  }
  updateCastBar();

  $("#voices-find").addEventListener("click", () => openLibrary(S.job.group));
  $("#voices-manage").addEventListener("click", () => openVoices(j.group, j.group_name));
  $("#voices-refresh").addEventListener("click", async (e) => {
    e.currentTarget.disabled = true;
    try { await loadGroupVoices(j.group, true); syncVoiceOptions(); toast(`${S.voices.length} voices in this group`); }
    catch (err) { toast(err.message); }
    e.currentTarget.disabled = false;
  });

  $("#cast-save").addEventListener("click", async () => {
    const changed = cards.filter((c) => c.dirty());
    const charChanged = charCards.filter((c) => c.dirty());
    const missing = changed.find((c) => !c.value().character);
    if (missing) { toast("Type who this speaker is"); missing.name.focus(); return; }
    stopAudio();
    $("#cast-save").disabled = true;
    let r = null;
    try {
      for (const c of charChanged) {
        await api(`/api/jobs/${encodeURIComponent(j.id)}/characters/${encodeURIComponent(c.charName)}`,
          { method: "PUT", body: JSON.stringify(c.value()) });
      }
      for (const c of changed) {
        r = await api(`/api/jobs/${encodeURIComponent(j.id)}/speakers/${encodeURIComponent(c.spkId)}`,
          { method: "PUT", body: JSON.stringify(c.value()) });
      }
      S.chars = await api(`/api/groups/${encodeURIComponent(j.group)}/characters`);
      toast(r && r.unresolved.length ? `Saved. ${r.unresolved.length} still to set.` : "Saved");
      await renderProject();
      renderBody(true);
    } catch (e) { toast(e.message); updateCastBar(); }
  });
}

/* ------------------------------------------------------------------ script */
const SYNC = { ok: ["Fits lips", "s-ok"], fast: ["Slightly fast", "s-fast"], slow: ["Slightly slow", "s-slow"],
               long: ["Too long", "s-long"], short: ["Too short", "s-short"] };
function renderScript() {
  const j = S.job;
  const KEEP = S.info.keep_original || "ORIGINAL";
  const whoOf = (s) => s.character || speakerName(s.speaker);
  const who = [...new Set(j.segments.filter((s) => s.kind === "speech").map(whoOf))];
  const f = S.filter;
  const changed = j.segments.filter((s) => s.changed && j.has_output).length;
  const segs = j.segments.filter((s) =>
    (!f.who || whoOf(s) === f.who) &&
    (!f.bad || ["long", "short", "fast", "slow"].includes(s.sync)) &&
    (!f.q || (s.text + " " + s.hindi).toLowerCase().includes(f.q.toLowerCase())));
  const tip = j.status === "needs_voices" && j.unresolved.length
    ? `<div class="script-tip">Name each speaker below (▶ to hear them). Then listen to the lines with ▶ Original: if a line has the wrong character, click the name on that line. Then go to <a data-go2="cast">Cast</a> to choose voices.</div>` : "";
  $("#p-body").innerHTML = `${tip}${speakerStrip()}
    <div class="script-bar">
      <input type="text" id="f-q" placeholder="Search lines…" value="${esc(f.q)}">
      <select id="f-who"><option value="">All characters</option>${who.map((w) => `<option ${w === f.who ? "selected" : ""}>${esc(w)}</option>`).join("")}</select>
      <label class="check small"><input type="checkbox" id="f-bad" ${f.bad ? "checked" : ""}> Only lines that don’t fit</label>
      <span class="spacer"></span>
      ${changed ? `<span class="small muted">${changed} changed</span><button class="btn btn-primary btn-sm" id="apply">Apply changes</button>` : ""}
    </div>
    <div class="lines">${segs.map((s) => lineCard(s, KEEP)).join("") || `<p class="muted">No lines match.</p>`}</div>`;
  $("#f-q").addEventListener("input", (e) => { f.q = e.target.value; clearTimeout(S._fq); S._fq = setTimeout(() => { renderScript(); $("#f-q").focus(); $("#f-q").setSelectionRange(f.q.length, f.q.length); }, 250); });
  $("#f-who").addEventListener("change", (e) => { f.who = e.target.value; renderScript(); });
  $("#f-bad").addEventListener("change", (e) => { f.bad = e.target.checked; renderScript(); });
  $("#apply")?.addEventListener("click", () => runJob(false));
  $("[data-go2]")?.addEventListener("click", (e) => setTab(e.target.dataset.go2));
  $$(".spk").forEach((row) => {
    const spk = row.dataset.spk;
    $(".spk-hear", row).addEventListener("click", (e) => playUrl(`/media/${encodeURIComponent(j.id)}/speaker/${encodeURIComponent(spk)}.mp3`, e.currentTarget));
    $(".spk-sel", row).addEventListener("change", async (e) => {
      let v = e.target.value;
      if (v === "__new") {
        v = await ask({ title: `Who is ${spk.replace("speaker_", "Speaker ")}?`, text: "All of this speaker’s lines get this name.", value: "", ok: "Save" });
        if (!v) { S.sig = ""; renderScript(); return; }
      }
      stopAudio();
      try { await nameSpeaker(spk, v); } catch (err) { toast(err.message); S.sig = ""; renderScript(); }
    });
  });
  $$(".line").forEach(bindLine);
  $$("textarea").forEach(autosize);
}
// who says this line: pick another character, or a new one
function speakerName(spk) {
  const sp = S.job.speakers.find((x) => x.id === spk);
  return sp?.character && sp.character !== (S.info.keep_original || "ORIGINAL") ? sp.character : spk.replace("speaker_", "Speaker ");
}
function knownNames() {
  const KEEP = S.info.keep_original || "ORIGINAL", names = new Set();
  S.job.speakers.forEach((x) => x.character && x.character !== KEEP && names.add(x.character));
  S.job.segments.forEach((x) => x.character && x.character !== KEEP && names.add(x.character));
  (S.chars || []).forEach((c) => names.add(c.name));
  return [...names].sort();
}
// name a whole speaker (all its lines) from the Script; the voice is picked in Cast
async function nameSpeaker(spk, character) {
  const sp = S.job.speakers.find((x) => x.id === spk);
  await api(`/api/jobs/${encodeURIComponent(S.job.id)}/speakers/${encodeURIComponent(spk)}`, {
    method: "PUT", body: JSON.stringify({ character, voice_id: null, name_only: true }) });
  const known = (S.chars || []).find((c) => c.name === character && c.voice_id);
  toast(known ? `${sp ? sp.all_lines || sp.lines : "All"} lines are now ${character} (voice already set)`
              : `All lines of ${speakerName(spk)} are now ${character}. Pick a voice in Cast.`, 4500);
  await fetchJob(); renderAction(S.job); renderTabs(S.job); renderSteps(S.job);
  S.sig = ""; renderScript();
}
function speakerStrip() {
  const KEEP = S.info.keep_original || "ORIGINAL";
  const spk = S.job.speakers.filter((x) => x.all_lines || x.lines);
  if (!spk.length) return "";
  const names = knownNames();
  return `<div class="spk-strip card">
    <div class="spk-strip-head"><b>Speakers in this video</b><span class="small muted">Changing a name here changes all of that speaker’s lines. The name on a line below changes only that line.</span></div>
    <div class="spk-list">${spk.map((x) => {
      const nm = x.character && x.character !== KEEP ? x.character : "";
      return `<div class="spk" data-spk="${esc(x.id)}">
        <button class="btn btn-icon spk-hear" title="Hear this speaker">▶</button>
        <div class="spk-txt"><div class="small muted">${esc(x.id.replace("speaker_", "Speaker "))} · ${x.lines} ${x.lines === 1 ? "line" : "lines"}</div>
          <select class="spk-sel ${nm ? "" : "unset"}">
            <option value="" ${nm ? "" : "selected"} disabled>Who is this?</option>
            ${names.map((n) => `<option ${n === nm ? "selected" : ""}>${esc(n)}</option>`).join("")}
            ${nm && !names.includes(nm) ? `<option selected>${esc(nm)}</option>` : ""}
            <option value="__new">＋ New character…</option>
            <option value="${esc(KEEP)}" ${x.character === KEEP ? "selected" : ""}>Don’t dub (keep original voice)</option>
          </select></div>
      </div>`; }).join("")}</div></div>`;
}
function whoPicker(s, KEEP) {
  if (s.kind === "effort") return `<span class="who-chip" style="background:#9a9a9a">Sound</span>`;
  const manual = (s.note || "").includes("manual-character");
  const names = new Set();
  S.job.speakers.forEach((x) => x.character && x.character !== KEEP && names.add(x.character));
  S.job.segments.forEach((x) => x.character && x.character !== KEEP && names.add(x.character));
  (S.chars || []).forEach((c) => names.add(c.name));
  const cur = s.character === KEEP ? "__keep" : manual ? s.character : "";
  const def = `Speaker: ${speakerName(s.speaker)}`;
  const label = s.character === KEEP ? "Original voice" : s.character || speakerName(s.speaker);
  return `<label class="who-pick ${manual ? "moved" : ""}" style="background:${colorFor(s.character || s.speaker)}" title="${manual ? "You changed who says this line" : "Who says this line? Changes only this line"}">
      <span>${esc(label)}</span><span class="caret">▾</span>
      <select class="who-sel">
        <option value="" ${cur === "" ? "selected" : ""}>${esc(def)}</option>
        <optgroup label="Said by">${[...names].sort().map((n) => `<option value="${esc(n)}" ${cur === n ? "selected" : ""}>${esc(n)}</option>`).join("")}</optgroup>
        <option value="__new">＋ New character…</option>
      </select></label>${manual ? `<span class="small muted moved-note">changed</span>` : ""}`;
}
function target(p) { return Math.max(3, Math.round((p.end - p.start) * 12)); }
function lineCard(s, KEEP) {
  const sound = s.kind === "effort" || s.character === KEEP;
  const [syncText, syncCls] = sound ? ["Original kept", "s-none"] : SYNC[s.sync] || ["Not recorded", "s-none"];
  return `
  <div class="card line ${sound ? "effort" : ""} ${s.changed && S.job.has_output ? "changed" : ""}" data-sid="${s.id}">
    <div class="line-side">
      <span class="time">${fmtTime(s.start)}</span>
      ${whoPicker(s, KEEP)}
      <span class="sync ${syncCls}">${syncText}</span>
    </div>
    <div class="phrases">${S.splitSid === s.id ? `<div class="split-tip">✂ Click the word where the other person starts talking</div>` : ""}${s.phrases.map((p, k) => `
      <div class="phrase">
        <div class="en">${S.splitSid === s.id ? p.text.split(" ").map((w, i) => (k || i)
            ? `<span class="sw" data-k="${k}" data-w="${i}" title="Start the new line here">${esc(w)}</span>` : `<span>${esc(w)}</span>`).join(" ")
          : esc(p.text)}<span class="dur">${(p.end - p.start).toFixed(1)}s</span></div>
        ${sound ? `<div class="muted small" style="padding-top:8px">${s.kind === "effort" ? "Sound — the actor’s original audio is kept" : "Not dubbed — original voice kept"}</div>`
          : !S.job.segments.some((x) => x.hindi) ? `<div class="muted small" style="padding-top:8px">Hindi is written after you choose voices</div>` : `
        <div class="hi-wrap"><textarea rows="1" data-k="${k}" lang="hi">${esc(p.hindi)}</textarea>
          <span class="fit ${fitBad(p) ? "bad" : ""}">${[...(p.hindi || "")].length}/${target(p)}</span></div>`}
      </div>`).join("")}
    </div>
    <div class="line-tools">
      ${sound ? "" : `<div class="emos">${s.emotion.map((e) => `<span class="emo">${esc(e)}</span>`).join("")}<button class="emo-add">${s.emotion.length ? "edit" : "+ emotion"}</button></div>`}
      <div class="play-row">
        <button class="btn btn-sm p-orig">▶ Original</button>
        ${s.kind === "speech" && (s.phrases.length > 1 || s.text.split(" ").length > 1)
          ? `<button class="btn btn-sm l-split ${S.splitSid === s.id ? "on" : ""}" title="Two people in one line? Split it">${S.splitSid === s.id ? "Cancel split" : "✂ Split"}</button>` : ""}
        ${sound ? "" : `<button class="btn btn-sm p-hi" ${s.pieces.length ? "" : "disabled"}>▶ Hindi</button>`}
      </div>
    </div>
  </div>`;
}
function fitBad(p) { const r = [...(p.hindi || "")].length / target(p); return r > 1.3 || r < 0.75; }
function autosize(t) { t.style.height = "auto"; t.style.height = `${t.scrollHeight + 2}px`; }

function bindLine(el) {
  const sid = Number(el.dataset.sid);
  const s = S.job.segments.find((x) => x.id === sid);
  const id = encodeURIComponent(S.job.id);
  $(".p-orig", el).addEventListener("click", (e) => playUrl(`/media/${id}/line/${sid}/original.mp3`, e.currentTarget, el));
  $(".p-hi", el)?.addEventListener("click", (e) => playUrl(`/media/${id}/line/${sid}/hindi.wav?v=${Date.now()}`, e.currentTarget, el));
  $$("textarea", el).forEach((t) => {
    t.addEventListener("input", () => {
      autosize(t);
      const p = s.phrases[Number(t.dataset.k)];
      const fit = t.parentElement.querySelector(".fit");
      fit.textContent = `${[...t.value].length}/${target(p)}`;
      fit.classList.toggle("bad", fitBad({ ...p, hindi: t.value }));
    });
    t.addEventListener("change", () => saveLine(sid, { phrases: $$("textarea", el).map((x) => x.value) }));
  });
  $(".emo-add", el)?.addEventListener("click", (e) => openEmotions(e.currentTarget, s));
  $(".l-split", el)?.addEventListener("click", () => { S.splitSid = S.splitSid === sid ? null : sid; S.sig = ""; renderScript(); });
  $$(".sw", el).forEach((b) => b.addEventListener("click", async () => {
    stopAudio();
    S.splitSid = null;
    try {
      const r = await api(`/api/jobs/${encodeURIComponent(S.job.id)}/lines/${sid}/split`, { method: "POST", body: JSON.stringify({ at: Number(b.dataset.k), word: Number(b.dataset.w) }) });
      await fetchJob(); renderAction(S.job); renderTabs(S.job); renderSteps(S.job);
      S.sig = ""; renderScript();
      const card = $(`.line[data-sid="${r.new_id}"]`);
      card?.scrollIntoView({ block: "center" }); card?.classList.add("flash");
      toast("Split into two lines. Click the name on the new line to set who says it.", 4500);
    } catch (err) { toast(err.message); }
  }));
  $(".who-sel", el)?.addEventListener("change", async (e) => {
    const v = e.target.value;
    stopAudio();
    if (v === "") { await saveLine(sid, { character: "" }); S.sig = ""; renderScript(); return; }  // back to its speaker
    // a line's own name tag changes only this line; the Speakers bar changes all of a speaker's lines
    let name = v;
    if (v === "__new") {
      name = await ask({ title: "Who says this line?", text: `“${s.text.slice(0, 110)}”`, value: "", ok: "Save" });
      if (!name) { S.sig = ""; renderScript(); return; }
    }
    try { await saveLine(sid, { character: name }); } catch (err) { toast(err.message); }
    S.sig = ""; renderScript();
  });
}

async function saveLine(sid, body) {
  try {
    await api(`/api/jobs/${encodeURIComponent(S.job.id)}/lines/${sid}`, { method: "PATCH", body: JSON.stringify(body) });
    toast("character" in body && !(S.chars || []).some((c) => c.name === body.character && c.voice_id) && body.character
      ? `Saved. Pick a voice for ${body.character} in the Cast tab`
      : S.job.has_output ? "Saved. Press “Apply changes” to re-record it" : "Saved");
    await fetchJob();
    renderAction(S.job); renderTabs(S.job); renderSteps(S.job);
    const card = $(`.line[data-sid="${sid}"]`);
    card?.classList.add("changed");
  } catch (e) { toast(e.message); }
}

function openEmotions(btn, s) {
  $(".emo-picker")?.remove();
  const chosen = new Set(s.emotion);
  const box = document.createElement("div");
  box.className = "card emo-picker";
  box.innerHTML = (S.info.emotions || []).map((e) => `<button class="${chosen.has(e) ? "on" : ""}" data-e="${e}">${e}</button>`).join("")
    + `<div style="width:100%;display:flex;justify-content:space-between;margin-top:6px"><span class="small muted">Pick up to 2</span><button class="btn btn-primary btn-sm" data-done>Done</button></div>`;
  document.body.appendChild(box);
  const r = btn.getBoundingClientRect();
  box.style.left = `${Math.min(window.innerWidth - 300, r.left + window.scrollX)}px`;
  box.style.top = `${r.bottom + window.scrollY + 6}px`;
  box.addEventListener("click", async (e) => {
    const b = e.target.closest("button"); if (!b) return;
    if (b.dataset.e) {
      if (chosen.has(b.dataset.e)) chosen.delete(b.dataset.e);
      else if (chosen.size < 2) chosen.add(b.dataset.e);
      $$("[data-e]", box).forEach((x) => x.classList.toggle("on", chosen.has(x.dataset.e)));
    } else if ("done" in b.dataset) {
      box.remove();
      if ([...chosen].join() !== s.emotion.join()) { await saveLine(s.id, { emotion: [...chosen] }); S.sig = ""; renderScript(); }
    }
  });
  setTimeout(() => document.addEventListener("click", function close(ev) {
    if (!box.contains(ev.target) && ev.target !== btn) { box.remove(); document.removeEventListener("click", close); }
  }), 0);
}

/* ------------------------------------------------------------------ audio */
function stopAudio() {
  S.audio.pause();
  $$(".line.playing").forEach((x) => x.classList.remove("playing"));
  if (S.playing?.btn) { S.playing.btn.textContent = S.playing.label; S.playing.btn.classList.remove("is-playing"); }
  S.playing = null;
}
function playUrl(url, btn, lineEl) {
  const same = S.playing && S.playing.url === url && !S.audio.paused;
  stopAudio();
  if (same) return;
  S.playing = { url, btn, label: btn.textContent };
  btn.textContent = btn.classList.contains("btn-icon") ? "■" : "■ Stop";
  btn.classList.add("is-playing");
  lineEl?.classList.add("playing");
  S.audio.src = url;
  S.audio.play().catch(() => { toast("Couldn’t play that audio"); stopAudio(); });
  S.audio.onended = () => stopAudio();
}

/* ------------------------------------------------------------------ log */
function renderLog() {
  const j = S.job;
  const box = $("#p-body .log");
  const text = (j.log || []).join("\n") || "Nothing yet.";
  if (box) { if (box.textContent !== text) { box.textContent = text; box.scrollTop = box.scrollHeight; } return; }
  $("#p-body").innerHTML = `<div class="card log"></div>`;
  $("#p-body .log").textContent = text;
  $("#p-body .log").scrollTop = 1e9;
}

/* ------------------------------------------------------------------ start */
/* /?embed=voices&gid=…&name=… shows only the Voices window (the Studio opens it over its page) */
const EMBED = new URLSearchParams(location.search).get("embed") === "voices";
function embedClosed() {
  // the Voices window and the voice library hand over to each other: only finish when neither is open
  setTimeout(() => { if (!document.querySelector("dialog[open]")) parent.postMessage({ type: "dubbit-voices-closed" }, location.origin); }, 60);
}
if (EMBED) {
  const q = new URLSearchParams(location.search);
  document.documentElement.classList.add("embed");
  openVoices(q.get("gid"), q.get("name") || "this group", q.get("tab") || null);
} else {
  loadInfo();
  route();
}
