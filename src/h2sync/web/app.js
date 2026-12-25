"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const RUNNING = ["scrobbles", "organize", "transfer", "covers", "playlists", "cleanup"];
const STEP_NAMES = {
  scrobbles: "Sending plays",
  organize: "Organizing your files",
  transfer: "Copying",
  covers: "Adding album covers",
  playlists: "Writing playlists",
  cleanup: "Cleaning up",
};
const KINDS = [
  ["playlists", "Playlists"],
  ["artists", "Artists"],
  ["genres", "Genres"],
  ["albums", "Albums"],
  ["books", "Audiobooks"],
  ["shows", "Podcasts"],
];
// The pages that choose what goes on the player, and their lists.
const LISTS = { music: ["playlists", "artists", "genres", "albums"], books: ["books"], shows: ["shows"] };
const PAGES = ["summary", ...Object.keys(LISTS), "changes"];
const HAS_TRACKS = ["albums", "shows"]; // rows that open to choose single songs or episodes
const pageKinds = () => KINDS.filter(([k]) => LISTS[S.page]?.includes(k));
const REASONS = {
  "whole album chosen": "its album is chosen",
  "artist chosen": "its artist is chosen",
  starred: "starred",
  "genre chosen": "its genre is chosen",
  "tracks chosen": "picked one by one",
  "audiobook chosen": "the book is chosen",
  "podcast chosen": "the podcast is chosen",
  playlists: "in a chosen playlist",
};
const NO_LIBRARY = {
  books: "No audiobooks. Add a library named Audiobooks in Navidrome.",
  shows: "No podcasts. Add a library named Podcasts in Navidrome.",
};
const PAGE_SIZE = 200;

const S = {
  info: { nas: false },
  servers: [],
  players: [],
  pid: localStorage.getItem("h2sync.player"),
  detail: null,
  lastLiveKey: undefined,
  page: "summary",
  segment: "artists",
  lib: {},
  libKey: {},
  libQuery: {},
  libShown: {},
  albumTracks: {},
  openAlbums: new Set(),
  planRun: null, // the run whose plan is shown; the next one may still be worked out
  pending: null,
  saves: 0,
  touched: new Set(),
  saveTimer: null,
  drawerTab: "Copy",
  removeGone: false,
  events: null,
  renaming: false,
};

// ---------------------------------------------------------------- helpers

// Makes the children of el match html, changing only what differs, so scroll
// position, focus and typed text stay.
function morph(el, html) {
  const next = document.createElement(el.tagName);
  next.innerHTML = html;
  morphChildren(el, next);
}

function morphChildren(from, to) {
  const old = [...from.childNodes];
  const wanted = [...to.childNodes];
  wanted.forEach((b, i) => {
    const a = old[i];
    if (!a) return from.append(b);
    if (a.nodeType !== b.nodeType || a.nodeName !== b.nodeName || a.id !== b.id) return a.replaceWith(b);
    if (a.nodeType !== Node.ELEMENT_NODE) {
      if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue;
      return;
    }
    for (const { name } of [...a.attributes]) if (!b.hasAttribute(name)) a.removeAttribute(name);
    for (const { name, value } of b.attributes) if (a.getAttribute(name) !== value) a.setAttribute(name, value);
    morphChildren(a, b);
    if (a.nodeName === "INPUT" && a.type === "checkbox") a.checked = b.checked;
    if (a.nodeName === "OPTION") a.selected = b.selected;
  });
  old.slice(wanted.length).forEach((n) => n.remove());
}

// The server's matching (Python's fnmatchcase): * ? [abc] [!abc], case matters.
function globMatcher(pattern) {
  let re = "";
  for (let i = 0; i < pattern.length; i++) {
    const c = pattern[i];
    if (c === "*") re += ".*";
    else if (c === "?") re += ".";
    else if (c === "[") {
      const from = i + (pattern[i + 1] === "!" ? 2 : 1);
      const end = pattern.indexOf("]", from + 1);
      if (end < 0) re += "\\[";
      else {
        re += `[${from > i + 1 ? "^" : ""}${pattern.slice(from, end).replace(/[\\\]\[^]/g, "\\$&")}]`;
        i = end;
      }
    } else re += c.replace(/[\\^$.|?*+()[\]{}/]/g, "\\$&");
  }
  try {
    const compiled = new RegExp(`^${re}$`, "su");
    return (name) => compiled.test(name);
  } catch {
    return () => false; // e.g. the range [z-a], which matches nothing
  }
}

function fmtBytes(n) {
  n = Number(n) || 0;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < units.length - 1) {
    n /= 1000;
    i++;
  }
  return `${n >= 100 || i === 0 ? n.toFixed(0) : n.toFixed(1)} ${units[i]}`;
}

function fmtDuration(s) {
  if (s == null) return "";
  s = Math.round(s);
  if (s < 60) return `${s} s`;
  const m = Math.round(s / 60);
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
}

function plural(n, word, many) {
  return `${n} ${n === 1 ? word : many || word + "s"}`;
}

function when(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const days = Math.floor((new Date().setHours(0, 0, 0, 0) - new Date(d).setHours(0, 0, 0, 0)) / 864e5);
  if (days <= 0) return `today at ${time}`;
  if (days === 1) return `yesterday at ${time}`;
  if (days < 7) return `${days} days ago`;
  return d.toLocaleDateString();
}

let toastTimer = null;
function toast(message) {
  const el = $("#toast");
  el.textContent = message;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.hidden = true), 6000);
}

async function api(path, { method = "GET", body } = {}) {
  const opts = { method, headers: {}, credentials: "same-origin" };
  if (method !== "GET") {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body ?? {});
  }
  const r = await fetch(path, opts);
  const data = r.status === 204 ? null : await r.json().catch(() => null);
  if (r.status === 401 && !path.startsWith("/api/session")) {
    showSignIn();
    throw new Error("Sign in first");
  }
  if (!r.ok) {
    const detail = data && data.detail;
    throw new Error(typeof detail === "string" ? detail : detail ? JSON.stringify(detail) : `HTTP ${r.status}`);
  }
  return data;
}

const player = () => S.detail;
const run = () => S.detail?.state || null;
const plan = () => run()?.plan || null;
const phase = () => S.detail?.phase || "idle";
const busy = () => RUNNING.includes(phase());
const activeServer = () => S.servers.find((s) => s.active) || null;

// ---------------------------------------------------------------- start

async function boot() {
  applyTheme(localStorage.getItem("h2sync.theme"));
  bindEvents();
  try {
    S.info = await api("/api/info");
    const session = await api("/api/session");
    if (session.required && !session.signed_in) return showSignIn();
    await loadAll();
  } catch (e) {
    setLcd("H2Sync can't be reached", e.message);
  }
  setInterval(() => document.visibilityState === "visible" && refreshPlayers(), 4000);
}

async function loadAll() {
  S.servers = await api("/api/servers");
  await refreshPlayers(true);
}

async function refreshPlayers(first = false) {
  if (!S.servers.length) return render();
  let players;
  try {
    players = await api("/api/players");
  } catch {
    return;
  }
  const before = JSON.stringify(S.players.map((p) => [p.id, p.connected, p.name]));
  S.players = players;
  if (!S.pid || !players.some((p) => p.id === S.pid)) {
    const pick = players.find((p) => p.connected) || players[0];
    if (pick) return selectPlayer(pick.id);
  }
  const current = players.find((p) => p.id === S.pid);
  if (first && current) return selectPlayer(current.id);
  if (before !== JSON.stringify(players.map((p) => [p.id, p.connected, p.name]))) {
    if (current && S.detail && current.connected !== S.detail.connected) await loadDetail();
    render();
  }
}

function selectPlayer(pid) {
  S.pid = pid;
  localStorage.setItem("h2sync.player", pid);
  S.detail = null;
  S.lastLiveKey = undefined;
  S.lib = {};
  S.libKey = {};
  S.albumTracks = {};
  S.planRun = null;
  S.touched.clear();
  S.openAlbums.clear();
  S.removeGone = false;
  if (S.events) S.events.close();
  S.events = new EventSource(`/api/players/${encodeURIComponent(pid)}/events`);
  S.events.onmessage = (e) => onLive(JSON.parse(e.data));
  return loadDetail();
}

async function loadDetail() {
  if (!S.pid) return;
  const load = (S.loads = (S.loads || 0) + 1);
  try {
    const detail = await api(`/api/players/${encodeURIComponent(S.pid)}`);
    if (load !== S.loads) return; // a later request has newer details
    if (unsaved() && S.detail?.selection) detail.selection = S.detail.selection;
    if (detail.state?.plan) S.planRun = detail.run_id;
    else if (detail.state && detail.phase === "planning") {
      detail.state.plan = plan();
      detail.notes = S.detail?.notes || [];
    }
    S.detail = detail;
    // Live events are compared with the plan shown, also when the first
    // event came before these details did.
    S.lastLiveKey = liveKey({ run_id: detail.run_id, has_plan: !!detail.state?.plan && planCurrent() });
  } catch (e) {
    if (load === S.loads) toast(e.message);
    return;
  }
  if (S.detail.connected && S.detail.phase === "idle" && activeServer()) {
    planAgain();
  }
  render();
}

const liveKey = (live) => `${live.run_id}:${live.has_plan}`;

function onLive(live) {
  if (!S.detail || live.id !== S.pid) return;
  const key = liveKey(live);
  const changed = S.lastLiveKey !== undefined && key !== S.lastLiveKey;
  S.lastLiveKey = key;
  // A change of choices is worked out again: what's shown stays until then.
  const updating = live.phase === "planning" && ["planning", "ready"].includes(S.detail.phase);
  const ended = live.phase !== S.detail.phase && ["done", "cancelled", "error"].includes(live.phase);
  S.detail.phase = live.phase;
  S.detail.connected = live.connected;
  if (changed) S.detail.run_id = live.run_id;
  if (live.state) S.detail.state = { ...live.state, plan: changed && !updating && !live.has_plan ? null : plan() };
  // After a sync, check the card again so the lists and space show what's on it now.
  if (ended && live.phase === "done" && live.connected) planAgain();
  if (ended || (changed && !updating) || (live.has_plan && !planCurrent())) return loadDetail();
  renderLive();
}

async function planAgain() {
  if (!S.pid) return;
  try {
    await api(`/api/players/${encodeURIComponent(S.pid)}/plan`, { method: "POST" });
  } catch (e) {
    toast(e.message);
  }
}

// ---------------------------------------------------------------- choices

// The plan shown is the newest one, and no choice made since is missing from it.
const planCurrent = () => !!plan() && S.planRun === S.detail.run_id;
const unsaved = () => !!S.pending || S.saves > 0;

function selection() {
  return S.detail?.selection;
}

function changeSelection(key, value, labels) {
  const sel = selection();
  if (!sel) return;
  sel[key] = value;
  if (labels) sel.labels = { ...(sel.labels || {}), ...labels };
  S.pending = { ...(S.pending || {}), [key]: value };
  if (labels) S.pending.labels = { ...(S.pending.labels || {}), ...labels };
  clearTimeout(S.saveTimer);
  S.saveTimer = setTimeout(saveSelection, 600);
  renderSummary();
  renderMusicRows();
  renderLive();
}

async function saveSelection() {
  const body = S.pending;
  S.pending = null;
  if (!body || !S.pid) return;
  const pid = S.pid;
  let failed = false;
  S.saves++;
  try {
    const saved = await api(`/api/players/${encodeURIComponent(pid)}/selection`, { method: "PUT", body });
    if (!S.pending && S.saves === 1 && S.pid === pid && S.detail) S.detail.selection = saved;
  } catch (e) {
    toast(e.message);
    failed = true;
  }
  S.saves--;
  if (failed) S.touched.clear();
  if (failed || (S.detail?.phase === "ready" && !planCurrent())) return loadDetail();
  for (const [k] of pageKinds()) loadLib(k);
  renderLive();
}

function toggle(list, id, on) {
  const out = (list || []).filter((x) => x !== id);
  if (on) out.push(id);
  return out;
}

function toggleItem(kind, item, on) {
  const sel = selection();
  S.touched.add(`${kind}:${item.id}`);
  if (kind === "playlists") return changeSelection("names", toggle(sel.names, item.name, on));
  if (kind === "artists") return changeSelection("artists", toggle(sel.artists, item.id, on), { [item.id]: item.name });
  if (kind === "albums")
    return changeSelection("albums", toggle(sel.albums, item.id, on), { [item.id]: `${item.artist} - ${item.name}` });
  if (kind === "books")
    return changeSelection("books", toggle(sel.books, item.id, on), { [item.id]: `${item.artist} - ${item.album || item.name}` });
  if (kind === "shows") {
    const rest = (sel.shows || []).filter((i) => i !== item.id && !(item.chosen_as || []).includes(i));
    return changeSelection("shows", on ? [...rest, item.id] : rest);
  }
  if (kind === "genres") {
    const rest = (sel.genres || []).filter((g) => !(item.chosen_as || []).includes(g) && g !== item.name);
    return changeSelection("genres", on ? [...rest, item.name] : rest);
  }
}

function toggleTrack(track, on) {
  S.touched.add(`tracks:${track.id}`);
  changeSelection("tracks", toggle(selection().tracks, track.id, on), { [track.id]: track.label });
}

function rowState(kind, item) {
  const why = (item.reasons || []).map((r) => REASONS[r] || r).join(", ");
  if (item.chosen) return { checked: true, implied: false, note: "" };
  if (item.by_pattern) return { checked: true, implied: true, note: "matches a chosen name pattern" };
  if (S.touched.has(`${kind}:${item.id}`)) return { checked: false, implied: false, note: "" };
  if (item.tracks > 0 && item.after_sync >= item.tracks)
    return { checked: true, implied: true, note: why ? `On the player: ${why}` : "On the player" };
  if (item.after_sync > 0)
    return { checked: false, implied: false, note: `${item.after_sync} of ${item.tracks} on the player${why ? `: ${why}` : ""}` };
  return { checked: false, implied: false, note: "" };
}

// ---------------------------------------------------------------- rendering

function render() {
  renderSource();
  renderSwitcher();
  const hasServer = S.servers.length > 0;
  const p = player();
  $("#devhead").hidden = !p;
  $("#foot").hidden = !p;
  $("#tabbar").hidden = !p;
  $("#page-empty").hidden = !!p;
  if (!hasServer) {
    renderAddServer();
  } else if (!p) {
    renderNoPlayer();
  }
  for (const id of PAGES) $(`#page-${id}`).hidden = !p || S.page !== id;
  $("#check").hidden = !p;
  if (!p) {
    setLcd(hasServer ? "Plug in your player" : "Add your Navidrome server to start", "");
    return;
  }
  $("#pname").textContent = p.name;
  const cap = plan()?.capacity;
  const total = cap?.total || run()?.device?.total;
  $("#psub").textContent = [
    total ? `${fmtBytes(total)} card` : p.connected ? "" : "Not plugged in",
    p.last_sync ? `last synced ${when(p.last_sync.at)}` : "",
  ]
    .filter(Boolean)
    .join(", ");
  $$(".tab[data-page], .tabbar button").forEach((t) => t.setAttribute("aria-selected", t.dataset.page === S.page));
  renderSummary();
  if (LISTS[S.page]) renderMusic();
  renderChanges($("#page-changes"));
  if (document.body.classList.contains("drawer-open")) renderChanges($("#drawerChanges"));
  renderLive();
}

function renderLive() {
  renderLcd();
  renderFoot();
  const lock = busy();
  $$(".page:not(#page-empty) input, .chip button, #patternForm button").forEach((el) => (el.disabled = lock));
}

function renderSource() {
  const server = activeServer();
  const players = S.players
    .map(
      (p) => `<button class="src${p.id === S.pid ? " on" : ""}" data-player="${esc(p.id)}"${p.id === S.pid ? ' aria-current="true"' : ""}>
      <span class="dot${p.connected ? "" : " off"}" aria-hidden="true"></span>
      <span>${esc(p.name)}<small>${esc(p.connected ? playerLine(p) : p.last_seen ? `seen ${when(p.last_seen)}` : "not plugged in")}</small></span>
      ${p.connected && p.id === S.pid && !busy() ? `<span class="eject" data-eject title="Eject ${esc(p.name)}">⏏</span>` : "<span></span>"}
    </button>`,
    )
    .join("");
  $("#source").innerHTML = `
    <h2>Server</h2>
    <button class="src" data-servers><span class="dot${server ? "" : " off"}" aria-hidden="true"></span>
      <span>${esc(server ? server.name : "Add a server")}<small>${esc(server ? hostOf(server.url) : "")}</small></span><span></span></button>
    <h2>Players</h2>
    ${players || '<p class="muted" style="margin: 4px 10px">None yet</p>'}`;
}

function playerLine(p) {
  if (RUNNING.includes(p.phase)) return "syncing";
  return p.rockbox?.target ? `Rockbox, ${p.rockbox.target}` : "plugged in";
}

const hostOf = (url) => {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
};

function renderSwitcher() {
  const sw = $("#switcher");
  sw.innerHTML = S.players
    .map((p) => `<option value="${esc(p.id)}"${p.id === S.pid ? " selected" : ""}>${esc(p.name)}${p.connected ? "" : " (not plugged in)"}</option>`)
    .join("");
  sw.hidden = S.players.length === 0;
}

function setLcd(line1, line2, progress) {
  $("#lcd1").textContent = line1;
  $("#lcd2").textContent = line2 || "";
  const bar = $("#lcdbar");
  bar.hidden = progress === undefined;
  bar.classList.toggle("indeterminate", progress === null);
  if (progress != null) bar.firstElementChild.style.width = `${Math.round(progress * 100)}%`;
}

function renderLcd() {
  const p = player();
  if (!p) return;
  const st = run();
  const ph = phase();
  const pl = plan();
  if (!p.connected) {
    return setLcd(`${p.name} isn't plugged in`, p.last_sync ? `Last synced ${when(p.last_sync.at)}` : "");
  }
  if (!activeServer()) return setLcd("Add your Navidrome server to start", "");
  if (ph === "idle" || ph === "planning") return setLcd(`Checking ${p.name}`, st?.step || "", null);
  if (ph === "error") return setLcd(`${p.name} ${st?.sync_started ? "didn't finish syncing" : "couldn't be checked"}`, st?.error || "", undefined);
  if (RUNNING.includes(ph)) {
    const t = st.transfer;
    const index = RUNNING.indexOf(ph) + 1;
    let detail = st.step || STEP_NAMES[ph];
    let progress = null;
    if (ph === "transfer" && t) {
      progress = t.bytes_done / Math.max(t.bytes_total, 1);
      const left = t.eta_s ? `, ${fmtDuration(t.eta_s)} left` : "";
      detail = t.current
        ? `Copying ${Math.min(t.files_done + 1, t.files_total)} of ${t.files_total}: ${t.current.label}`
        : `Copying ${t.files_total} songs${left}`;
      if (t.current && t.eta_s >= 5) detail += ` (${fmtDuration(t.eta_s)} left)`;
    }
    return setLcd(`Syncing ${p.name} (step ${index} of ${RUNNING.length})`, detail, progress);
  }
  if (ph === "done" || ph === "cancelled") {
    const r = st.result || {};
    const summary = [
      r.downloaded ? `${plural(r.downloaded, "song")} copied` : "",
      r.deleted ? `${r.deleted} removed` : "",
      r.scrobbled ? `${plural(r.scrobbled, "play")} sent` : "",
      r.failed ? `${r.failed} failed` : "",
    ]
      .filter(Boolean)
      .join(", ");
    if (st.device?.ejected) return setLcd(`It's safe to unplug ${p.name}`, summary);
    return ph === "done"
      ? setLcd(`Sync finished. You can eject ${p.name}.`, summary || "Nothing needed changing")
      : setLcd("Sync cancelled", "Copied songs are kept; the next sync continues from there.");
  }
  if (ph === "ready" && pl) {
    if (st.device?.ejected) return setLcd(`It's safe to unplug ${p.name}`, "");
    if (p.review) return setLcd(`${p.name} needs a look`, "Not synced automatically. Check the changes, then sync.");
    if (pl.nothing_to_do) {
      const last = p.last_sync;
      const done = last && !last.cancelled
        ? `Synced ${when(last.at)}: ${plural(last.downloaded || 0, "song")} copied. You can eject it.`
        : "Nothing to copy, remove or send";
      return setLcd(`${p.name} is up to date`, done);
    }
    const parts = [
      pl.downloads ? `${plural(pl.downloads, "song")} to copy` : "",
      pl.convert?.songs ? `${pl.convert.songs} as MP3` : "",
      pl.deletions + pl.duplicates ? `${pl.deletions + pl.duplicates} to remove` : "",
      pl.moves ? `${pl.moves} to organize` : "",
      pl.scrobbles.pending ? `${plural(pl.scrobbles.pending, "play")} to send` : "",
    ].filter(Boolean);
    // Converting runs at Navidrome's pace, which the card's write speed doesn't tell.
    const est = pl.estimate_s && !pl.convert?.songs ? `, about ${fmtDuration(pl.estimate_s)}` : "";
    return setLcd(`${p.name} is ready to sync`, parts.join(", ") + est);
  }
  setLcd(p.name, st?.step || "");
}

// ---------------------------------------------------------------- summary

function renderSummary() {
  const p = player();
  if (!p) return;
  const st = run();
  const pl = plan();
  const dev = st?.device || {};
  const link = dev.link || {};
  const rb = p.rockbox || {};
  const server = activeServer();
  const cap = pl?.capacity;
  const banners = [];
  if (st?.error) banners.push(`<div class="banner error"><p>${esc(st.error)}</p></div>`);
  if (p.review)
    banners.push(
      `<div class="banner"><p><strong>Not synced automatically:</strong> ${esc(p.review.join("; "))}. Check the changes, then press Sync.</p></div>`,
    );
  const notes = [...(p.notes || [])];
  if (link.slow) notes.unshift(`${p.name} is connected at USB Full Speed: copying will crawl. Try another cable or port.`);
  if (pl && !pl.fits) notes.unshift(`Not enough space: ${fmtBytes(pl.download_bytes)} to copy, ${fmtBytes(dev.free)} free.`);
  if (pl && pl.selection && nothingChosen(selection())) notes.push("Nothing chosen for this player yet: open Music to choose what goes on it.");
  if (notes.length) banners.push(`<div class="banner">${notes.map((n) => `<p>${esc(n)}</p>`).join("")}</div>`);
  const last = p.last_sync;
  const lastText = last
    ? `${when(last.at)[0].toUpperCase()}${when(last.at).slice(1)}: ${plural(last.downloaded || 0, "song")} copied, ${plural(last.scrobbled || 0, "play")} sent${last.cancelled ? " (cancelled)" : ""}`
    : "Not synced yet";
  const facts = [
    ["Player", rb.target ? `Rockbox on ${rb.target}${rb.version ? `, ${rb.version}` : ""}` : p.connected ? "Rockbox" : "Not plugged in"],
    cap ? ["Card", `${fmtBytes(cap.total)}, ${fmtBytes(cap.after.free)} free after this sync`] : null,
    link.label ? ["Connection", `${link.label[0].toUpperCase()}${link.label.slice(1)}${dev.write_bps ? `, card writes at ${fmtBytes(dev.write_bps)}/s` : ""}`] : null,
    server ? ["Server", `${server.name} at ${hostOf(server.url)}, signed in as ${server.user}`] : null,
    ["Last sync", lastText],
  ].filter(Boolean);
  const opts = p.options || {};
  const auto = S.info.nas
    ? `<label class="opt first"><input type="checkbox" data-option="auto_sync"${p.auto_sync ? " checked" : ""}>
        <span>Sync automatically when plugged in<small>The NAS syncs ${esc(p.name)} as soon as it's connected, unless the sync would remove a lot. Then it waits for you here.</small></span></label>`
    : "";
  const cardOptions = p.connected
    ? `
      <label class="opt"><input type="checkbox" data-option="scrobble"${opts.scrobble ? " checked" : ""}><span>Send plays to Navidrome<small>Plays from Rockbox's playback log are scrobbled with their original times.</small></span></label>
      <label class="opt"><input type="checkbox" data-option="organize"${opts.organize ? " checked" : ""}><span>Organize my own files<small>Music you copied yourself is moved into Music/Artist/Album (Year). It's never deleted.</small></span></label>
      <label class="opt"><input type="checkbox" data-option="covers"${opts.covers ? " checked" : ""}><span>Add album covers<small>A cover.jpg in each album folder, for Rockbox's album art.</small></span></label>
      <label class="opt"><input type="checkbox" data-option="convert"${opts.convert ? " checked" : ""}><span>Convert lossless files to MP3<small>FLAC and other lossless files are copied as MP3: about a fifth of the space, and easier on the battery. Navidrome converts them, so the first sync takes longer. Files that are already MP3 or AAC are copied as they are.</small></span></label>
      ${convertOptions(opts)}
      <label class="subopt"><span>Podcast episodes<small>The newest ones of each chosen podcast. Older ones leave the player as new ones arrive.</small></span>
        <select data-option-select="episodes">${[1, 3, 5, 10, 20, 0]
          .map((k) => `<option value="${k}"${opts.episodes === k ? " selected" : ""}>${k ? `Newest ${k}` : "All"}</option>`)
          .join("")}</select></label>
      <label class="opt"><input type="checkbox" data-option="remove_gone"${opts.remove_gone ? " checked" : ""}><span>Remove songs the server no longer has<small>Off: they stay on the player.</small></span></label>
      <p>${
        S.renaming
          ? `<span class="rename"><input id="renameInput" value="${esc(p.name)}" aria-label="Player name"><button class="btn" data-rename-save>Save</button><button class="btn quiet" data-rename-cancel>Cancel</button></span>`
          : `<button class="linkish" data-rename>Rename ${esc(p.name)}</button>`
      }</p>`
    : `<p class="muted">Plug in ${esc(p.name)} to change what's on it.</p>`;
  morph($("#page-summary"), `
    <div>${banners.join("")}</div>
    <div class="summary">
      <div class="player${p.connected ? "" : " off"}" aria-hidden="true">
        <div class="screen"><b>Database</b>Files<br>Playlists<br>Recent Bookmarks<br>Settings<br>System</div>
        <div class="wheel"></div>
      </div>
      <div>
        ${S.info.nas ? auto : ""}
        <dl class="facts num">${facts.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
        ${p.connected ? `<div class="section"><h3>On this player</h3><div class="chosen" id="chips">${chipsHtml()}</div></div>` : ""}
        <div class="section"><h3>Options</h3>${cardOptions}</div>
      </div>
    </div>`);
}

function nothingChosen(sel) {
  if (!sel) return false;
  return !sel.starred && !["names", "patterns", "albums", "tracks", "artists", "genres", "books", "shows"].some((k) => (sel[k] || []).length);
}

// A podcast is usually its own artist: "Show - Show" is just "Show".
function showName(label = "") {
  const half = label.slice(0, (label.length - 3) / 2);
  return label === `${half} - ${half}` ? half : label;
}

function chipsHtml() {
  const sel = selection();
  if (!sel) return '<span class="muted">Loading</span>';
  const labels = sel.labels || {};
  const chips = [];
  if (sel.starred) chips.push(["Starred", "starred", "starred:"]);
  for (const n of sel.names || []) chips.push([n, "playlist", `names:${n}`]);
  for (const n of sel.patterns || []) chips.push([`names like “${n}”`, "playlists", `patterns:${n}`]);
  for (const a of sel.artists || []) chips.push([labels[a] || a, "artist", `artists:${a}`]);
  for (const g of sel.genres || []) chips.push([g, "genre", `genres:${g}`]);
  for (const a of sel.albums || []) chips.push([labels[a] || a, "album", `albums:${a}`]);
  for (const b of sel.books || []) chips.push([labels[b] || b, "audiobook", `books:${b}`]);
  for (const s of sel.shows || []) chips.push([showName(labels[s]) || S.lib.shows?.find?.((x) => x.id === s)?.name || s, "podcast", `shows:${s}`]);
  for (const t of sel.tracks || []) chips.push([labels[t] || t, "track", `tracks:${t}`]);
  if (!chips.length) return '<span class="muted">Nothing yet. Choose music on the Music page.</span>';
  return chips
    .map(
      ([name, kind, ref]) =>
        `<span class="chip">${esc(name)} <em>${esc(kind)}</em><button data-unchoose="${esc(ref)}" aria-label="Stop syncing ${esc(name)}">×</button></span>`,
    )
    .join("");
}

// ---------------------------------------------------------------- music

function renderMusic() {
  const p = player();
  const page = $(`#page-${S.page}`);
  if (!p.connected) {
    delete page.dataset.shown;
    page.innerHTML = `<p class="muted">Plug in ${esc(p.name)} to choose what goes on it. The choices are kept on the player.</p>`;
    return;
  }
  const sel = selection() || {};
  if (page.dataset.shown !== p.id) {
    page.dataset.shown = p.id;
    page.innerHTML = musicShell();
  }
  if (S.page === "music") {
    $("#starredText").textContent = pl_starred();
    $("#starredSwitch").checked = !!sel.starred;
  }
  $$("[data-segment]", page).forEach((b) => b.setAttribute("aria-pressed", b.dataset.segment === S.segment));
  $$("[data-pane]", page).forEach((el) => el.classList.toggle("current", S.page !== "music" || el.dataset.pane === S.segment));
  for (const [k] of pageKinds()) loadLib(k);
  renderMusicRows();
}

function musicShell() {
  if (S.page !== "music") return `<div class="panes single">${panesHtml()}</div>`;
  return `
    <div class="starred">
      <span class="star" aria-hidden="true">★</span>
      <div><strong>Starred</strong><p id="starredText"></p></div>
      <label class="switch"><input type="checkbox" id="starredSwitch" aria-label="Sync starred"><span></span></label>
    </div>
    <div class="segments" role="group" aria-label="Show">
      ${pageKinds().map(([k, t]) => `<button data-segment="${k}">${t}</button>`).join("")}
    </div>
    <div class="panes">
      ${panesHtml()}
    </div>`;
}

function panesHtml() {
  return pageKinds()
    .map(
        ([k, t]) => `<section class="pane" data-pane="${k}" aria-label="${t}">
          <header><h3>${t}</h3><span class="num" data-count="${k}"></span></header>
          <input class="search" type="search" placeholder="Search ${t.toLowerCase()}" data-search="${k}" value="${esc(S.libQuery[k] || "")}" aria-label="Search ${t.toLowerCase()}">
          ${k === "playlists" ? patternHtml : ""}
          <div class="list" data-list="${k}"><p class="empty">Loading</p></div>
        </section>`,
    )
    .join("");
}

const patternHtml = `<div class="patterns">
    <form id="patternForm" autocomplete="off">
      <input id="patternInput" placeholder="Name pattern, like Weekly-*" aria-label="Playlist name pattern" aria-describedby="patternHint" autocapitalize="off" spellcheck="false">
      <button class="btn" type="submit">Add</button>
    </form>
    <p id="patternHint" aria-live="polite"></p>
    <div class="chosen" id="patternChips"></div>
  </div>`;

function renderPatterns() {
  if (!$("#patternForm")) return;
  const patterns = selection()?.patterns || [];
  morph(
    $("#patternChips"),
    patterns
      .map((n) => `<span class="chip">${esc(n)}<button data-unchoose="${esc(`patterns:${n}`)}" aria-label="Remove the pattern ${esc(n)}">×</button></span>`)
      .join(""),
  );
  const typed = $("#patternInput").value.trim();
  const lists = Array.isArray(S.lib.playlists) ? S.lib.playlists : [];
  let hint = "";
  if (typed && lists.length) {
    const hits = lists.map((l) => l.name).filter(globMatcher(typed));
    const names = hits.slice(0, 3).join(", ") + (hits.length > 3 ? ` and ${hits.length - 3} more` : "");
    hint = hits.length ? `Matches ${plural(hits.length, "playlist")}: ${names}` : "Matches no playlist yet. * stands for any text, and upper and lower case matter.";
  }
  $("#patternHint").textContent = hint;
}

function addPattern() {
  const input = $("#patternInput");
  const pattern = input.value.trim();
  const sel = selection();
  if (!pattern || !sel || busy()) return;
  input.value = "";
  if ((sel.patterns || []).includes(pattern)) return renderPatterns();
  changeSelection("patterns", [...(sel.patterns || []), pattern]);
}

function pl_starred() {
  const s = plan()?.starred;
  if (s) return `Everything you've starred in Navidrome: ${plural(s.songs, "song")}, ${plural(s.albums, "album")}, ${plural(s.artists, "artist")}. A Starred playlist lists the songs, newest first.`;
  return "Everything you've starred in Navidrome: songs, albums and artists. A Starred playlist lists the songs, newest first.";
}

function libKey() {
  return plan() ? S.planRun : `${S.detail?.run_id}:none`;
}

async function loadLib(kind) {
  const key = libKey();
  if (S.lib[kind] && S.libKey[kind] === key) return;
  // The plan reads the library, and lists from before a change would undo it on screen.
  if (phase() === "planning" || phase() === "idle" || unsaved() || (plan() && !planCurrent())) return;
  S.libKey[kind] = key;
  const pid = S.pid;
  const base = `/api/players/${encodeURIComponent(pid)}/library`;
  let items;
  const tracks = {};
  try {
    items = await api(`${base}/${kind}`);
    if (HAS_TRACKS.includes(kind))
      for (const { id } of items.filter((x) => S.openAlbums.has(x.id))) tracks[id] = await api(`${base}/${kind}/${encodeURIComponent(id)}`).catch(() => []);
  } catch (e) {
    items = { error: e.message };
  }
  if (S.pid !== pid || S.libKey[kind] !== key) return;
  if (unsaved() || phase() === "planning") {
    S.libKey[kind] = null;
    return;
  }
  S.lib[kind] = items;
  if (HAS_TRACKS.includes(kind) && !items.error) {
    for (const it of items) delete S.albumTracks[it.id];
    Object.assign(S.albumTracks, tracks);
  }
  for (const t of S.touched) if (t.startsWith(`${kind}:`) || (HAS_TRACKS.includes(kind) && t.startsWith("tracks:"))) S.touched.delete(t);
  renderMusicRows(kind);
}

function renderMusicRows(only) {
  if (!LISTS[S.page] || !player()?.connected) return;
  if (!only || only === "playlists") renderPatterns();
  for (const [kind] of pageKinds()) {
    if (only && only !== kind) continue;
    const list = $(`[data-list="${kind}"]`);
    if (!list) continue;
    const items = S.lib[kind];
    const count = $(`[data-count="${kind}"]`);
    if (!items) {
      list.innerHTML = `<p class="empty">${phase() === "planning" || phase() === "idle" ? "Reading the library" : "Loading"}</p>`;
      continue;
    }
    if (items.error) {
      list.innerHTML = `<p class="empty">${esc(items.error)}</p>`;
      continue;
    }
    const sel = selection() || {};
    const patterns = kind === "playlists" ? (sel.patterns || []).map(globMatcher) : [];
    for (const it of items) refreshChosen(kind, it, sel, patterns);
    if (count) count.textContent = `${items.filter((i) => i.chosen).length} chosen`;
    const q = (S.libQuery[kind] || "").toLowerCase();
    const matches = q ? items.filter((i) => `${i.name} ${i.artist || ""}`.toLowerCase().includes(q)) : items;
    const shown = S.libShown[kind] || PAGE_SIZE;
    if (!matches.length) {
      list.innerHTML = `<p class="empty">${q ? "Nothing matches" : NO_LIBRARY[kind] || `No ${kind} on the server`}</p>`;
      continue;
    }
    morph(
      list,
      matches.slice(0, shown).map((it) => rowHtml(kind, it)).join("") +
        (matches.length > shown ? `<button class="more" data-more="${kind}">Show more (${matches.length - shown} left)</button>` : ""),
    );
  }
}

function refreshChosen(kind, it, sel, patterns) {
  if (kind === "artists") it.chosen = (sel.artists || []).includes(it.id);
  else if (kind === "albums") {
    it.chosen = (sel.albums || []).includes(it.id);
    const tracks = S.albumTracks[it.id];
    if (tracks) it.chosen_tracks = tracks.filter((t) => (sel.tracks || []).includes(t.id)).length;
  } else if (kind === "books") {
    it.chosen = (sel.books || []).includes(it.id);
  } else if (kind === "shows") {
    const ids = sel.shows || [];
    it.chosen = ids.includes(it.id) || (it.chosen_as || []).some((i) => ids.includes(i));
    const episodes = S.albumTracks[it.id];
    if (episodes) it.chosen_tracks = episodes.filter((t) => (sel.tracks || []).includes(t.id)).length;
  } else if (kind === "playlists") {
    it.chosen = (sel.names || []).includes(it.name);
    it.by_pattern = !it.chosen && patterns.some((matches) => matches(it.name));
  } else if (kind === "genres") {
    const names = sel.genres || [];
    it.chosen = names.includes(it.name) || (it.chosen_as || []).some((g) => names.includes(g));
  }
}

function dot(it) {
  const on = it.on_card || 0;
  const cls = it.tracks && on >= it.tracks ? "full" : on > 0 ? "part" : "none";
  const title = cls === "full" ? "All on the player" : cls === "part" ? `${on} of ${it.tracks} on the player` : "Not on the player";
  return `<span class="card ${cls}" title="${title}"></span>`;
}

function rowHtml(kind, it) {
  const s = rowState(kind, it);
  let meta = "";
  let sub = s.note;
  if (kind === "playlists") meta = plural(it.tracks, "song");
  if (kind === "artists") meta = plural(it.albums, "album");
  if (kind === "genres") meta = plural(it.tracks, "song");
  if (kind === "books") {
    meta = fmtDuration(it.duration);
    sub = [it.artist, s.note].filter(Boolean).join(" · ");
  }
  if (kind === "shows") meta = plural(it.tracks, "episode");
  if (kind === "albums") {
    meta = it.chosen_tracks && !it.chosen ? `${it.chosen_tracks} of ${it.tracks} songs` : it.year || "";
    sub = [`${it.artist}`, s.note].filter(Boolean).join(" · ");
  }
  const size = it.bytes != null ? fmtBytes(it.bytes) : "";
  const end =
    HAS_TRACKS.includes(kind)
      ? `<button class="disc" data-album="${esc(it.id)}" data-album-kind="${kind}" aria-expanded="${S.openAlbums.has(it.id)}" aria-label="Show ${kind === "shows" ? "episodes" : "songs"}">▸</button>`
      : dot(it);
  const row = `<label class="row${s.implied ? " implied" : ""}" title="${esc(s.note)}">
      <input type="checkbox" data-kind="${kind}" data-id="${esc(it.id)}"${s.checked ? " checked" : ""}${busy() ? " disabled" : ""}>
      <span class="name">${esc(it.name)}${sub ? `<small>${esc(sub)}</small>` : ""}</span>
      <span class="meta num">${esc(meta)}</span>
      <span class="size num">${esc(size)}</span>
      ${end}
    </label>`;
  if (!HAS_TRACKS.includes(kind) || !S.openAlbums.has(it.id)) return row;
  const tracks = S.albumTracks[it.id];
  if (!tracks) return row + '<p class="empty">Loading</p>';
  const sel = selection() || {};
  return (
    row +
    tracks
      .map((t) => {
        const chosen = (sel.tracks || []).includes(t.id);
        const ts = rowState("tracks", { ...t, chosen });
        return `<label class="row track${ts.implied ? " implied" : ""}" title="${esc(ts.note)}">
        <input type="checkbox" data-track="${esc(t.id)}" data-album-of="${esc(it.id)}"${ts.checked ? " checked" : ""}${busy() ? " disabled" : ""}>
        <span class="name">${esc(t.title)}${ts.note && !chosen ? `<small>${esc(ts.note)}</small>` : ""}</span>
        <span class="meta num">${kind === "shows" ? fmtDuration(t.duration) : t.track ?? ""}</span><span class="size num">${fmtBytes(t.bytes)}</span>${dot(t)}</label>`;
      })
      .join("")
  );
}

async function openAlbum(kind, id) {
  if (S.openAlbums.has(id)) {
    S.openAlbums.delete(id);
    return renderMusicRows(kind);
  }
  S.openAlbums.add(id);
  renderMusicRows(kind);
  if (!S.albumTracks[id]) {
    try {
      S.albumTracks[id] = await api(`/api/players/${encodeURIComponent(S.pid)}/library/${kind}/${encodeURIComponent(id)}`);
    } catch (e) {
      S.openAlbums.delete(id);
      toast(e.message);
    }
    renderMusicRows(kind);
  }
}

// ---------------------------------------------------------------- changes

function changeTabs(pl) {
  const s = pl.scrobbles;
  const remove = [
    ...pl.deletion_items.map((d) => [d.label, fmtBytes(d.size)]),
    ...pl.duplicate_items.map((d) => [`Second copy: ${d.path}`, fmtBytes(d.size)]),
    ...pl.stale_playlists.map((d) => [`Playlist file ${d.file}`, ""]),
  ];
  return {
    Copy: {
      count: pl.downloads,
      rows: pl.download_items.map((d) => [
        d.label + (d.replaces ? " (replaces the copy on the player)" : ""),
        d.convert ? `about ${fmtBytes(d.size)} as MP3` : fmtBytes(d.size),
      ]),
    },
    Remove: { count: pl.deletions + pl.duplicates + pl.stale_playlists.length, rows: remove },
    Organize: { count: pl.moves, rows: pl.move_items.map((m) => [`${m.from} → ${m.to}`, ""]) },
    "Plays to send": { count: s.pending, rows: s.items.map((x) => [x.label, x.when]) },
    "Not on the server": { count: pl.unmatched_files + pl.orphans, rows: [
      ...pl.orphan_items.map((o) => [`${o.label} (synced before, gone from the server)`, fmtBytes(o.size)]),
      ...pl.unmatched_items.map((u) => [u, "left as is"]),
    ] },
  };
}

function renderChanges(el) {
  const pl = plan();
  if (!pl) {
    el.innerHTML = `<p class="muted" style="padding: 14px 18px">${phase() === "planning" ? "Checking what's changed" : "No changes worked out yet"}</p>`;
    return;
  }
  const tabs = changeTabs(pl);
  if (!tabs[S.drawerTab]) S.drawerTab = "Copy";
  const tab = tabs[S.drawerTab];
  let extra = "";
  if (S.drawerTab === "Remove")
    extra = `<p class="notes">Nothing you copied yourself is removed. Songs leave the player only when nothing you've chosen still wants them.</p>`;
  if (S.drawerTab === "Not on the server" && pl.orphans)
    extra = `<label class="opt"><input type="checkbox" id="removeGone"${S.removeGone ? " checked" : ""}><span>Also remove the ${plural(pl.orphans, "song")} the server no longer has (${fmtBytes(pl.orphan_bytes)})<small>For this sync only. They stay otherwise, in case the server is only missing them for now.</small></span></label>`;
  if (S.drawerTab === "Plays to send" && !pl.scrobbles.enabled)
    extra = `<p class="notes">Sending plays is off for this player (Summary, Options).</p>`;
  else if (S.drawerTab === "Plays to send" && !pl.scrobbles.logging)
    extra = `<p class="notes">No playback log on the player. Turn on Settings > Playback > Logging in Rockbox.</p>`;
  const more = tab.count > tab.rows.length ? `<div class="row"><span class="muted">…and ${tab.count - tab.rows.length} more</span><span></span></div>` : "";
  morph(el, `<div class="dtabs" role="tablist">${Object.entries(tabs)
    .map(([k, v]) => `<button class="tab" role="tab" data-dtab="${esc(k)}" aria-selected="${k === S.drawerTab}">${esc(k)} <span class="count num">${v.count}</span></button>`)
    .join("")}</div>
    <div class="dlist">${extra}${tab.rows.map(([a, b]) => `<div class="row"><span class="name">${esc(a)}</span><span class="size num">${esc(b)}</span></div>`).join("") || (extra ? "" : '<p class="muted" style="padding: 8px 18px">Nothing</p>')}${more}</div>`);
}

// ---------------------------------------------------------------- capacity and actions

function renderFoot() {
  const p = player();
  if (!p) return;
  const pl = plan();
  const cap = pl?.capacity;
  const st = run();
  const ph = phase();
  const syncBtn = $("#sync");
  if (cap) {
    const pct = (v) => `${(100 * Math.max(v, 0)) / cap.total}%`;
    const synced = ph === "done";
    const now = synced ? cap.after.music : cap.music;
    const after = cap.after.music;
    const kept = Math.min(now, after);
    const add = Math.max(after - now, 0);
    const rem = Math.max(now - after, 0);
    const other = cap.other;
    const fits = pl.fits || synced;
    $("#capbar").innerHTML =
      `<i class="audio" style="width:${pct(kept)}"></i>` +
      (rem ? `<i class="rem" style="width:${pct(rem)}" title="Removed by this sync"></i>` : "") +
      (add ? `<i class="add" style="width:${pct(Math.min(add, cap.free))}" title="Copied by this sync"></i>` : "") +
      `<i class="own" style="width:${pct(cap.after.own)}"></i><i class="other" style="width:${pct(other)}"></i>`;
    $("#legend").innerHTML =
      `<span><i style="background:var(--audio)"></i>Music <b>${fmtBytes(kept)}</b></span>` +
      (add ? `<span><i style="background:color-mix(in srgb,var(--audio) 45%,transparent)"></i>To copy <b>${fmtBytes(add)}</b></span>` : "") +
      (rem ? `<span><i style="background:color-mix(in srgb,var(--danger) 45%,transparent)"></i>To remove <b>${fmtBytes(rem)}</b></span>` : "") +
      (cap.after.own ? `<span><i style="background:var(--own)"></i>Your own files <b>${fmtBytes(cap.after.own)}</b></span>` : "") +
      `<span><i style="background:var(--other)"></i>Other <b>${fmtBytes(other)}</b></span>` +
      (fits
        ? `<span class="muted">${synced ? "Free" : "Free after sync"} <b>${fmtBytes(cap.after.free)}</b></span>`
        : `<span class="toofull">Doesn't fit: ${fmtBytes(-cap.after.free)} too much. Untick something.</span>`);
  } else {
    const dev = st?.device || {};
    $("#capbar").innerHTML = dev.total ? `<i class="other" style="width:${(100 * (dev.total - dev.free)) / dev.total}%"></i>` : "";
    $("#legend").innerHTML = dev.total ? `<span class="muted">${fmtBytes(dev.free)} free of ${fmtBytes(dev.total)}</span>` : "";
  }
  const running = RUNNING.includes(ph);
  syncBtn.textContent = running ? "Cancel sync" : "Sync";
  syncBtn.classList.toggle("primary", !running);
  syncBtn.disabled = !p.connected || (!running && !(ph === "ready" && pl && planCurrent() && !unsaved() && pl.fits && !pl.nothing_to_do) && ph !== "done");
  if (ph === "done" || ph === "cancelled") {
    syncBtn.textContent = "Check again";
    syncBtn.disabled = !p.connected;
  }
  $("#eject").hidden = !p.connected || running || st?.device?.ejected;
  const n = pl ? pl.downloads + pl.deletions + pl.duplicates + pl.moves + pl.scrobbles.pending : 0;
  $("#showChanges").textContent = n ? `Show changes (${n})` : "Show changes";
  $("#showChanges").disabled = !pl || ["done", "cancelled"].includes(ph) || running;
}

async function onSync() {
  const ph = phase();
  const p = player();
  if (RUNNING.includes(ph)) {
    await api(`/api/players/${encodeURIComponent(S.pid)}/cancel`, { method: "POST" }).catch((e) => toast(e.message));
    return;
  }
  if (ph === "done" || ph === "cancelled") return planAgain();
  const pl = plan();
  if (pl?.big_removal) {
    const ok = await confirmDialog(
      `Remove ${plural(pl.deletions, "song")} from ${p.name}?`,
      "This sync removes a large part of what's on the player, because those songs are no longer chosen. Check Show changes if that's not what you expect.",
      "Sync and remove",
    );
    if (!ok) return;
  }
  try {
    const body = { remove_gone: S.removeGone || null, run_id: S.planRun };
    await api(`/api/players/${encodeURIComponent(S.pid)}/sync`, { method: "POST", body });
  } catch (e) {
    toast(e.message);
  }
}

async function onEject() {
  try {
    const r = await api(`/api/players/${encodeURIComponent(S.pid)}/eject`, { method: "POST" });
    toast(r.message || "Ejected");
    await refreshPlayers();
    await loadDetail();
  } catch (e) {
    toast(e.message);
  }
}

function confirmDialog(title, text, yes) {
  const dlg = $("#confirmDialog");
  $("#confirmTitle").textContent = title;
  $("#confirmText").textContent = text;
  $("#confirmYes").textContent = yes;
  dlg.showModal();
  return new Promise((resolve) => {
    const done = (v) => {
      dlg.close();
      resolve(v);
    };
    $("#confirmYes").onclick = () => done(true);
    $("#confirmNo").onclick = () => done(false);
    dlg.oncancel = () => resolve(false);
  });
}

// ---------------------------------------------------------------- options

function convertOptions(opts) {
  const other = plan()?.convert?.other_format || 0;
  const rows = [];
  if (opts.convert)
    rows.push(`<label class="subopt"><span>Bitrate<small>256 kbps sounds the same as the original to most ears.</small></span>
      <select data-option-select="convert_bitrate">${[128, 192, 256, 320]
        .map((k) => `<option value="${k}"${opts.convert_bitrate === k ? " selected" : ""}>${k} kbps</option>`)
        .join("")}</select></label>`);
  if (opts.convert || other) {
    const change = opts.convert ? "Convert them too" : "Copy the originals again";
    const hint = !plan()
      ? "Checking which ones differ."
      : !other
      ? "All of them match this setting."
      : `${plural(other, "song")} ${other === 1 ? "has" : "have"} a different format. ${
          opts.convert_existing ? "The next sync replaces them, which can take a while." : "Only newly copied songs use this setting."
        }`;
    rows.push(`<label class="subopt"><span>Songs already on the player<small>${hint}</small></span>
      <select data-option-select="convert_existing">
        <option value="0"${opts.convert_existing ? "" : " selected"}>Leave as they are</option>
        <option value="1"${opts.convert_existing ? " selected" : ""}>${change}</option></select></label>`);
  }
  return rows.length ? `<div class="subopts">${rows.join("")}</div>` : "";
}

async function setOption(name, value) {
  try {
    const detail = await api(`/api/players/${encodeURIComponent(S.pid)}/options`, { method: "PUT", body: { [name]: value } });
    S.detail = { ...S.detail, ...detail, state: S.detail.state };
    if (name === "player_name") await refreshPlayers();
    render();
  } catch (e) {
    toast(e.message);
    loadDetail();
  }
}

// ---------------------------------------------------------------- servers, sign-in, empty pages

function serverFormHtml() {
  return `<form class="form" id="inlineServerForm" autocomplete="off">
      <label><span>Address</span><input name="url" placeholder="https://music.example.net" required inputmode="url"></label>
      <label><span>Username</span><input name="user" required autocapitalize="off" autocomplete="username"></label>
      <label><span>Password</span><input name="password" type="password" required autocomplete="current-password"></label>
      <p class="hint">The password isn't stored: a login token made from it is.</p>
      <p class="error" hidden></p>
      <div class="row-actions"><button class="btn primary" type="submit">Sign in</button></div>
    </form>`;
}

// The players refresh calls render() every few seconds; redrawing a page
// that holds a form would clear what's being typed.
function setEmptyPage(view, html) {
  const page = $("#page-empty");
  if (page.dataset.view === view) return;
  page.dataset.view = view;
  page.innerHTML = html;
}

function renderAddServer() {
  setEmptyPage(
    "add-server",
    `<h2>Add your Navidrome server</h2>
    <p>H2Sync copies music from it to your player and sends your plays back to it.</p>${serverFormHtml()}`,
  );
}

function renderNoPlayer() {
  setEmptyPage(
    "no-player",
    S.info.nas
      ? `<h2>Plug in your player</h2><p>Connect it to the NAS by USB. It shows up here as soon as it's mounted.</p>`
      : `<h2>Plug in your player</h2><p>Connect it by USB, or put its card in a reader. Players with a Rockbox folder show up here on their own.</p>`,
  );
}

function showSignIn() {
  $("#devhead").hidden = true;
  $("#foot").hidden = true;
  $("#tabbar").hidden = true;
  for (const id of PAGES) $(`#page-${id}`).hidden = true;
  const page = $("#page-empty");
  page.hidden = false;
  page.dataset.view = "sign-in";
  page.innerHTML = `<h2>Sign in to H2Sync</h2>
    <form class="form" id="signInForm"><label><span>Password</span><input name="password" type="password" required autocomplete="current-password"></label>
    <p class="error" hidden></p><div class="row-actions"><button class="btn primary" type="submit">Sign in</button></div></form>`;
  setLcd("Sign in to H2Sync", "");
  $("#signInForm input").focus();
}

function openServers(editId) {
  const dlg = $("#serversDialog");
  $("#serverList").innerHTML = S.servers
    .map(
      (s) => `<li><div><strong>${esc(s.name)}</strong>${s.active ? " (in use)" : ""}<small>${esc(s.user)} at ${esc(s.url)}</small></div>
        ${s.active ? "" : `<button class="btn" data-activate="${esc(s.id)}">Use</button>`}
        <button class="btn" data-edit-server="${esc(s.id)}">Edit</button>
        <button class="btn danger" data-remove-server="${esc(s.id)}" aria-label="Remove ${esc(s.name)}">Remove</button></li>`,
    )
    .join("");
  const form = $("#serverForm");
  form.reset();
  const s = S.servers.find((x) => x.id === editId);
  form.id.value = s ? s.id : "";
  if (s) {
    form.name.value = s.name;
    form.url.value = s.url;
    form.user.value = s.user;
  }
  form.password.placeholder = s ? "Leave empty to keep the saved login" : "";
  $("#serverSave").textContent = s ? "Save" : "Add server";
  $("#serverError").hidden = true;
  if (!dlg.open) dlg.showModal();
}

async function submitServer(form, errorEl) {
  const data = Object.fromEntries(new FormData(form));
  const body = { name: data.name || "Navidrome", url: data.url, user: data.user, password: data.password || null };
  errorEl.hidden = true;
  const button = form.querySelector('[type="submit"]');
  button.disabled = true;
  try {
    if (data.id) await api(`/api/servers/${encodeURIComponent(data.id)}`, { method: "PUT", body });
    else await api("/api/servers", { method: "POST", body });
    S.servers = await api("/api/servers");
    return true;
  } catch (e) {
    errorEl.textContent = e.message;
    errorEl.hidden = false;
    return false;
  } finally {
    button.disabled = false;
  }
}

// ---------------------------------------------------------------- theme

function applyTheme(theme) {
  if (theme) document.documentElement.dataset.theme = theme;
  const dark = theme ? theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  $("#theme").textContent = dark ? "Light" : "Dark";
}

// ---------------------------------------------------------------- events

function showPage(page) {
  S.page = page;
  render();
}

function openDrawer(open) {
  document.body.classList.toggle("drawer-open", open);
  if (open) {
    renderChanges($("#drawerChanges"));
    $("#closeDrawer").focus();
  }
}

function bindEvents() {
  document.addEventListener("click", async (e) => {
    const t = e.target;
    const tab = t.closest("[data-page]");
    if (tab) return showPage(tab.dataset.page);
    if (t.closest("[data-eject]")) {
      e.stopPropagation();
      return onEject();
    }
    const src = t.closest("[data-player]");
    if (src) return selectPlayer(src.dataset.player);
    if (t.closest("[data-servers]")) return openServers();
    const seg = t.closest("[data-segment]");
    if (seg) {
      S.segment = seg.dataset.segment;
      return renderMusic();
    }
    const disc = t.closest("[data-album]");
    if (disc) {
      e.preventDefault();
      return openAlbum(disc.dataset.albumKind, disc.dataset.album);
    }
    const more = t.closest("[data-more]");
    if (more) {
      S.libShown[more.dataset.more] = (S.libShown[more.dataset.more] || PAGE_SIZE) + PAGE_SIZE;
      return renderMusicRows(more.dataset.more);
    }
    const un = t.closest("[data-unchoose]");
    if (un) {
      const [key, ...rest] = un.dataset.unchoose.split(":");
      const value = rest.join(":");
      if (key === "starred") return changeSelection("starred", false);
      return changeSelection(key, (selection()[key] || []).filter((x) => x !== value));
    }
    const dtab = t.closest("[data-dtab]");
    if (dtab) {
      S.drawerTab = dtab.dataset.dtab;
      renderChanges($("#drawerChanges"));
      return renderChanges($("#page-changes"));
    }
    if (t.closest("[data-rename]")) {
      S.renaming = true;
      renderSummary();
      return $("#renameInput")?.focus();
    }
    if (t.closest("[data-rename-cancel]")) {
      S.renaming = false;
      return renderSummary();
    }
    if (t.closest("[data-rename-save]")) {
      const name = $("#renameInput").value.trim();
      S.renaming = false;
      if (name) return setOption("player_name", name);
      return renderSummary();
    }
    const act = t.closest("[data-activate]");
    if (act) {
      await api(`/api/servers/${encodeURIComponent(act.dataset.activate)}/activate`, { method: "POST" }).catch((x) => toast(x.message));
      S.servers = await api("/api/servers");
      openServers();
      if (S.detail?.state) S.detail.state.plan = null;
      S.planRun = null;
      S.lib = {};
      S.libKey = {};
      S.albumTracks = {};
      await planAgain();
      return loadDetail();
    }
    const edit = t.closest("[data-edit-server]");
    if (edit) return openServers(edit.dataset.editServer);
    const rm = t.closest("[data-remove-server]");
    if (rm) {
      const s = S.servers.find((x) => x.id === rm.dataset.removeServer);
      if (!(await confirmDialog(`Remove ${s.name}?`, "Its saved login is deleted. Choices on your players are kept.", "Remove"))) return;
      await api(`/api/servers/${encodeURIComponent(s.id)}`, { method: "DELETE" }).catch((x) => toast(x.message));
      S.servers = await api("/api/servers");
      openServers();
      return render();
    }
  });

  document.addEventListener("change", (e) => {
    const t = e.target;
    if (t.matches("[data-kind]")) {
      const kind = t.dataset.kind;
      const item = (S.lib[kind] || []).find((x) => String(x.id) === t.dataset.id);
      if (!item) return;
      const state = rowState(kind, item);
      if (state.implied && !t.checked) {
        t.checked = true;
        return toast(`${item.name} is on the player because ${state.note.replace(/^On the player: /, "") || "of another choice"}. Untick that instead.`);
      }
      return toggleItem(kind, item, t.checked);
    }
    if (t.matches("[data-track]")) {
      const track = (S.albumTracks[t.dataset.albumOf] || []).find((x) => x.id === t.dataset.track);
      if (!track) return;
      const state = rowState("tracks", { ...track, chosen: (selection().tracks || []).includes(track.id) });
      if (state.implied && !t.checked) {
        t.checked = true;
        return toast(`${track.title} is on the player because ${state.note.replace(/^On the player(: )?/, "") || "of another choice"}. Untick that instead.`);
      }
      return toggleTrack(track, t.checked);
    }
    if (t.id === "starredSwitch") return changeSelection("starred", t.checked);
    if (t.id === "removeGone") {
      S.removeGone = t.checked;
      return;
    }
    if (t.matches("[data-option]")) return setOption(t.dataset.option, t.checked);
    if (t.matches("[data-option-select]")) {
      const name = t.dataset.optionSelect;
      return setOption(name, name === "convert_existing" ? t.value === "1" : Number(t.value));
    }
    if (t.id === "switcher") return selectPlayer(t.value);
  });

  document.addEventListener("input", (e) => {
    const t = e.target;
    if (t.id === "patternInput") return renderPatterns();
    if (t.matches("[data-search]")) {
      S.libQuery[t.dataset.search] = t.value;
      S.libShown[t.dataset.search] = PAGE_SIZE;
      renderMusicRows(t.dataset.search);
    }
  });

  document.addEventListener("submit", async (e) => {
    const form = e.target;
    e.preventDefault();
    if (form.id === "patternForm") return addPattern();
    if (form.id === "signInForm") {
      const err = form.querySelector(".error");
      try {
        await api("/api/session", { method: "POST", body: { password: form.password.value } });
        $("#page-empty").hidden = true;
        await loadAll();
      } catch (x) {
        err.textContent = x.message;
        err.hidden = false;
      }
    } else if (form.id === "inlineServerForm") {
      if (await submitServer(form, form.querySelector(".error"))) await refreshPlayers(true).then(render);
    } else if (form.id === "serverForm") {
      if (await submitServer(form, $("#serverError"))) {
        $("#serversDialog").close();
        render();
        planAgain();
      }
    }
  });

  $("#serverCancel").onclick = () => $("#serversDialog").close();
  $("#check").onclick = () => planAgain();
  $("#sync").onclick = onSync;
  $("#eject").onclick = onEject;
  $("#showChanges").onclick = () => openDrawer(true);
  $("#closeDrawer").onclick = () => openDrawer(false);
  $("#scrim").onclick = () => openDrawer(false);
  $("#theme").onclick = () => {
    const dark =
      document.documentElement.dataset.theme === "dark" ||
      (!document.documentElement.dataset.theme && matchMedia("(prefers-color-scheme: dark)").matches);
    const theme = dark ? "light" : "dark";
    localStorage.setItem("h2sync.theme", theme);
    applyTheme(theme);
  };
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") openDrawer(false);
  });
}

boot();
