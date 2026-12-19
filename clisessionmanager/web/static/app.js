/* CLISessionManager — web interface. Plain JS, no build step, no external resources. */
"use strict";

const TOKEN = document.querySelector('meta[name="clisessionmanager-token"]').content;
const VERSION = document.querySelector('meta[name="clisessionmanager-version"]').content;

const S = {
  overview: null,          // /api/overview
  sessions: {},            // tool key -> [session]
  filters: {},             // tool key -> {states:Set|null, flag:null, text:""}
  sort: {},                // tool key -> {key, asc}
  sel: new Set(),          // selected ids on the current tool page
  selTool: null,
  jobs: new Map(),         // job id -> job (polled)
  search: null,            // last search job result
  backups: null,
  backupSel: new Set(),
  discovery: null,
  drawer: null,            // {tool, id}
};

// --- helpers ------------------------------------------------------------------------

async function api(path, body) {
  const opts = { headers: { "X-CLISessionManager-Token": TOKEN } };
  if (body !== undefined) {
    opts.method = "POST";
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let r;
  try { r = await fetch(path, opts); }
  catch (e) { throw new Error("CLISessionManager is not running any more (start it again, then reload this page)"); }
  let data = null;
  try { data = await r.json(); } catch (e) { data = { error: r.statusText }; }
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
}

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (k === "style") el.style.cssText = v;          // CSSOM: allowed by the page's CSP
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  add(el, kids);
  return el;
}
function add(el, kids) {
  for (const k of kids.flat(Infinity)) {
    if (k === null || k === undefined || k === false) continue;
    el.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return el;
}
function put(el, ...kids) { el.replaceChildren(); return add(el, kids); }
const $ = (sel) => document.querySelector(sel);

function human(n) {
  n = Number(n || 0);
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return i === 0 ? `${n.toFixed(0)} B` : `${n.toFixed(1)} ${units[i]}`;
}
function fmtDate(v) {
  if (!v) return "–";
  const d = typeof v === "number" ? new Date(v) : new Date(v);
  if (isNaN(d)) return "–";
  const p = (x) => String(x).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function ago(v) {
  if (!v) return "";
  const s = (Date.now() - new Date(v).getTime()) / 1000;
  if (s < 90) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  if (s < 86400 * 45) return `${Math.round(s / 86400)} days ago`;
  return fmtDate(v).slice(0, 10);
}
function plural(n, word, many) { return `${n} ${n === 1 ? word : (many || word + "s")}`; }

function tool(key) { return (S.overview && S.overview.tools.find((t) => t.key === key)) || null; }
function stateOf(t, key) {
  return (t && t.states.find((s) => s.key === key)) || { key, label: key, style: "grey", meaning: "" };
}
function stateBadge(t, key) {
  const st = stateOf(t, key);
  return h("span", { class: `badge st-${st.style}`, title: st.meaning }, st.label);
}
function flagBadges(t, flags) {
  return (flags || []).filter((f) => t && t.flags[f]).map((f) =>
    h("span", { class: `badge st-${t.flags[f].style}`, title: t.flags[f].meaning }, t.flags[f].label));
}
function highlight(text, q) {
  if (!q) return [text];
  const out = [];
  const lower = text.toLowerCase(), ql = q.toLowerCase();
  let i = 0;
  for (;;) {
    const j = lower.indexOf(ql, i);
    if (j < 0) { out.push(text.slice(i)); break; }
    out.push(text.slice(i, j), h("mark", {}, text.slice(j, j + q.length)));
    i = j + q.length;
  }
  return out;
}
function copy(text) {
  (navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject())
    .then(() => toast("Copied", text, "ok", 2500))
    .catch(() => toast("Copy failed", text, "bad"));
}
function reveal(path) {
  api("/api/reveal", { path }).catch((e) => toast("Cannot open", e.message, "bad"));
}
function store(key, val) {
  try { if (val === undefined) return localStorage.getItem(key); localStorage.setItem(key, val); }
  catch (e) { return null; }
}

// --- toasts / modals ------------------------------------------------------------------

function toast(title, text, kind, ms) {
  const el = h("div", { class: `toast ${kind || ""}` },
    h("div", { class: "t" }, title, h("button", { class: "x", "aria-label": "Dismiss", onclick: () => el.remove() }, "✕")),
    text ? h("div", { class: "txt", title: text }, text) : null);
  $("#toasts").append(el);
  if (ms !== 0) setTimeout(() => el.remove(), ms || 6000);
  return el;
}

function modal({ title, body, actions, wide }) {
  const root = $("#modal-root");
  const close = () => { root.replaceChildren(); document.removeEventListener("keydown", onKey); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  document.addEventListener("keydown", onKey);
  const foot = h("div", { class: "modal-foot" });
  const box = h("div", { class: `modal ${wide ? "wide" : ""}`, role: "dialog", "aria-modal": "true" },
    h("div", { class: "modal-head" }, h("h2", {}, title)),
    h("div", { class: "modal-body" }, body),
    foot);
  for (const a of actions || [{ label: "Close" }]) {
    foot.append(h("button", {
      class: `btn ${a.kind || ""}`, onclick: async () => {
        if (a.run) { const keep = await a.run(); if (keep === false) return; }
        close();
      },
    }, a.label));
  }
  const bd = h("div", { class: "backdrop", onclick: (e) => { if (e.target === bd) close(); } }, box);
  put(root, bd);
  const first = box.querySelector("input, select, textarea") || foot.lastChild;
  if (first) first.focus();
  return close;
}

function confirmBox(title, lines, label, kind) {
  return new Promise((resolve) => {
    modal({
      title, body: h("div", {}, lines),
      actions: [{ label: "Cancel", run: () => resolve(false) }, { label, kind: kind || "primary", run: () => resolve(true) }],
    });
  });
}

// --- jobs ---------------------------------------------------------------------------

const CHANGES = new Set(["revive", "delete", "purge-ghosts", "backup", "clean", "restore", "import", "move", "retention"]);
const DONE_TEXT = {
  revive: "Revive", delete: "Delete", "purge-ghosts": "Purge", backup: "Backup", clean: "Clean up",
  restore: "Restore", import: "Import", verify: "Verify", discover: "Discovery", search: "Search",
  move: "Move", retention: "Keep longer",
};

async function runOp(name, body, onDone) {
  let job;
  try { job = await api(`/api/ops/${name}`, body); }
  catch (e) { toast(`${DONE_TEXT[name] || name} failed`, e.message, "bad"); return null; }
  const bar = h("i");
  const txt = h("div", { class: "txt" }, "starting…");
  const el = h("div", { class: "toast" },
    h("div", { class: "t" }, job.title), txt, h("div", { class: "bar indet" }, bar));
  if (name !== "search") $("#toasts").append(el);
  S.jobs.set(job.id, job);
  renderNav();
  return new Promise((resolve) => {
    const tick = async () => {
      try { job = await api(`/api/jobs/${job.id}`); }
      catch (e) { txt.textContent = e.message; setTimeout(tick, 2000); return; }
      S.jobs.set(job.id, job);
      if (job.total) {
        bar.parentNode.classList.remove("indet");
        bar.style.width = `${Math.min(100, (100 * job.done) / job.total).toFixed(1)}%`;
      }
      const count = job.unit === "bytes" ? `${human(job.done)} of ${human(job.total)}`
        : job.total ? `${job.done} of ${job.total}` : job.done ? `${job.done.toLocaleString()} folders` : "";
      txt.textContent = [count, job.text].filter(Boolean).join(" · ");
      if (onDone && onDone.progress) onDone.progress(job);
      if (job.status === "queued" || job.status === "running") { setTimeout(tick, job.status === "queued" ? 800 : 500); return; }
      finish();
    };
    const finish = async () => {
      el.remove();
      const bad = job.status === "failed" || job.failed > 0;
      if (name !== "search") {
        const summary = job.status === "failed" ? job.error
          : job.results.length ? `${job.ok} ok${job.failed ? `, ${job.failed} failed` : ""}` : "done";
        const t = toast(`${DONE_TEXT[name] || name}: ${bad ? "problems" : "done"}`, summary, bad ? "bad" : "ok", bad ? 0 : 7000);
        if (job.results.length) {
          t.append(h("div", { class: "row", style: "margin-top:6px" },
            h("button", { class: "btn sm", onclick: () => { t.remove(); showJob(job); } }, "Details")));
        }
        if (bad && job.results.length) showJob(job);
      }
      if (CHANGES.has(job.kind)) await reloadAfterChange(job);
      renderNav();
      resolve(job);
      if (onDone && onDone.done) onDone.done(job);
    };
    tick();
  });
}

async function reloadAfterChange(job) {
  S.backups = null;
  for (const k of job.tools || []) delete S.sessions[k];
  try { S.overview = await api("/api/overview"); } catch (e) { /* shown elsewhere */ }
  render();
  if (S.drawer) openDrawer(S.drawer.tool, S.drawer.id, true);
}

function resultList(results) {
  return h("div", { class: "results" }, results.map((r) =>
    h("div", { class: `res ${r.ok ? "" : "bad"}` },
      h("div", { class: "m" }, r.ok ? "✔ " : "✘ ",
        r.tool ? h("span", { class: "mono" }, `${r.tool}:${(r.id || "").slice(0, 8)} `) : (r.id ? h("span", { class: "mono" }, `${r.id.slice(0, 8)} `) : null),
        r.title ? h("span", {}, `${r.title} — `) : null, r.message),
      r.details && r.details.length ? h("ul", {}, r.details.map((d) => h("li", {}, d))) : null)));
}

function showJob(job) {
  modal({
    title: job.title, wide: true,
    body: h("div", { class: "stack" },
      h("div", { class: "muted small" }, `${job.status} · started ${fmtDate(job.created * 1000)}`
        + (job.finished ? ` · took ${Math.max(0.1, job.finished - job.created).toFixed(1)} s` : "")),
      job.error ? h("div", { class: "res bad" }, job.error) : null,
      job.results && job.results.length ? resultList(job.results) : h("div", { class: "muted" }, "No per-session results.")),
  });
}

// --- data loading ---------------------------------------------------------------------

async function loadOverview(refresh) {
  S.overview = await api(`/api/overview${refresh ? "?refresh=1" : ""}`);
  if (refresh) { S.sessions = {}; S.backups = null; }
  return S.overview;
}
async function loadSessions(key, refresh) {
  if (refresh || !S.sessions[key]) {
    const d = await api(`/api/tools/${key}/sessions${refresh ? "?refresh=1" : ""}`);
    S.sessions[key] = d.sessions;
    if (refresh) {
      const t = await api(`/api/tools/${key}`);
      const i = S.overview.tools.findIndex((x) => x.key === key);
      if (i >= 0) S.overview.tools[i] = t;
    }
  }
  return S.sessions[key];
}

// --- routing --------------------------------------------------------------------------

function route() {
  const raw = location.hash.replace(/^#\/?/, "") || "overview";
  const [path, qs] = raw.split("?");
  const parts = path.split("/").map(decodeURIComponent);
  return { name: parts[0], arg: parts[1], params: new URLSearchParams(qs || "") };
}
function go(hash) { if (location.hash === hash) render(); else location.hash = hash; }

window.addEventListener("hashchange", () => { $("#sidenav").classList.remove("open"); closeDrawer(); render(); });

async function render() {
  const r = route();
  renderNav();
  const main = $("#main");
  try {
    if (!S.overview) await loadOverview();
    renderNav();
    if (r.name === "tool") return await renderTool(main, r.arg, r.params);
    if (r.name === "search") return await renderSearch(main, r.params);
    if (r.name === "discover") return await renderDiscover(main);
    if (r.name === "backups") return await renderBackups(main);
    if (r.name === "activity") return await renderActivity(main);
    if (r.name === "settings") return renderSettings(main);
    return renderOverview(main);
  } catch (e) {
    put(main, h("div", { class: "card" }, h("h2", {}, "Something went wrong"), h("p", { class: "muted" }, e.message),
      h("button", { class: "btn", onclick: () => location.reload() }, "Reload")));
  }
}

function renderNav() {
  const nav = $("#sidenav");
  const r = route();
  const link = (hash, label, opts = {}) => h("a", {
    href: hash, class: [opts.active ? "active" : "", opts.disabled ? "disabled" : ""].join(" "), title: opts.title,
  }, opts.pre, h("span", {}, label), opts.post);
  const kids = [link("#/overview", "Overview", { active: r.name === "overview" || !r.name })];
  if (S.overview) {
    const det = S.overview.tools.filter((t) => t.detected);
    kids.push(h("div", { class: "group" }, "Tools"));
    for (const t of det) {
      const worst = (t.findings || []).some((f) => f.level === "error") ? "err" : (t.findings || []).some((f) => f.level === "warn") ? "warn" : "";
      kids.push(link(`#/tool/${t.key}`, t.name, {
        active: r.name === "tool" && r.arg === t.key, title: t.mode ? t.mode.text : "",
        pre: h("span", { class: `mode-dot dot-${t.mode ? t.mode.style : "grey"}` }),
        post: [worst ? h("span", { class: `warn-dot ${worst === "err" ? "err-dot" : ""}`, title: "has problems" }) : null,
          h("span", { class: "count" }, t.total)],
      }));
    }
    const missing = S.overview.tools.filter((t) => !t.detected);
    if (missing.length) {
      kids.push(h("div", { class: "group" }, "Not installed"));
      for (const t of missing) kids.push(link("#/settings", t.name, { disabled: true, title: "not found on this machine" }));
    }
  }
  const running = [...S.jobs.values()].filter((j) => j.status === "running" || j.status === "queued").length;
  const missing = S.overview && S.overview.discovery ? S.overview.discovery.missing : 0;
  kids.push(h("div", { class: "group" }, "Recovery"),
    link("#/discover", "Discover", { active: r.name === "discover", post: missing ? h("span", { class: "count" }, missing) : null }),
    link("#/backups", "Backups", { active: r.name === "backups" }),
    h("div", { class: "group" }, "App"),
    link("#/activity", "Activity", { active: r.name === "activity", post: running ? h("span", { class: "count" }, `${running} running`) : null }),
    link("#/settings", "Settings & tools", { active: r.name === "settings" }));
  put(nav, ...kids);
}

// --- shared pieces ----------------------------------------------------------------------

function modeBox(t) {
  if (!t.mode) return null;
  const [head, ...rest] = t.mode.text.split(" — ");
  return h("div", { class: `mode st-${t.mode.style}` }, h("b", {}, head), h("span", {}, rest.join(" — ")));
}

function findingsBox(t, opts = {}) {
  const list = (t.findings || []).filter((f) => !opts.problemsOnly || f.level === "warn" || f.level === "error");
  if (!list.length) return opts.problemsOnly ? h("div", { class: "finding ok" }, h("span", { class: "ico" }, "✔"), h("div", { class: "body" }, "No problems found")) : null;
  const icon = { ok: "✔", info: "i", warn: "!", error: "✘" };
  return h("div", { class: "findings" }, list.map((f) => h("div", { class: `finding ${f.level}` },
    h("span", { class: "ico" }, icon[f.level]),
    h("div", { class: "body" },
      h("div", {}, f.message),
      f.fix ? h("div", { class: "fix" }, f.fix) : null,
      f.actions && f.actions.length ? h("div", { class: "acts" }, f.actions.map((a) =>
        h("button", { class: `btn sm ${a.danger ? "danger" : ""}`, onclick: () => doAction(t, a) }, a.label))) : null,
      f.ids && f.ids.length && opts.ids !== false ? h("details", { class: "ids" }, h("summary", {}, plural(f.ids.length, "id")),
        h("div", { class: "idlist" }, f.ids.map((i) => [h("a", { href: "#", onclick: (e) => { e.preventDefault(); openDrawer(t.key, i); } }, i.slice(0, 8)), " "]))) : null))));
}

async function doAction(t, a) {
  if (a.op === "filter") {
    S.filters[t.key] = { states: new Set([a.params.state]), flag: null, text: "" };
    return go(`#/tool/${t.key}`);
  }
  const sessions = (S.sessions[t.key] || []).filter((s) => a.ids.includes(s.id));
  if (a.op === "delete") return confirmDelete(t, sessions.length ? sessions : a.ids.map((id) => ({ id, short: id.slice(0, 8), title: "" })));
  if (a.op === "purge-ghosts") return confirmPurge(t, a.ids);
  if (a.op === "backup") return backupDialog(t, a.ids);
  if (a.op === "revive") return runOp("revive", { tool: t.key, ids: a.ids });
  if (a.op === "clean") return runOp("clean", { tool: t.key });
  if (a.op === "restore") return restoreDialog({ tool: t.key, paths: a.paths, lockPaths: true });
  if (a.op === "import") return runOp("import", { tool: a.params.tool || t.key, dir: a.params.dir, ids: a.ids });
  if (a.op === "move") return moveDialog(t, sessions.length ? sessions : a.ids.map((id) => ({ id, short: id.slice(0, 8), title: "" })), a.params.to);
  if (a.op === "retention") return retentionDialog(t, a.params.days);
}

// --- overview -------------------------------------------------------------------------

function renderOverview(main) {
  const o = S.overview;
  const det = o.tools.filter((t) => t.detected);
  const disc = o.discovery;
  const discCard = !disc
    ? h("div", { class: "card" }, h("div", { class: "row" },
        h("div", { class: "grow" }, h("h3", {}, "Look for lost sessions everywhere"),
          h("div", { class: "muted small" }, "Search your disks for stray copies of sessions and old backups. Takes about a minute at most.")),
        h("button", { class: "btn primary", onclick: () => go("#/discover") }, "Search the disks")))
    : disc.missing
      ? h("div", { class: "card" }, h("div", { class: "row" },
          h("div", { class: "grow" }, h("h3", {}, `${plural(disc.missing, "session")} exist only in backups or stray copies`),
            h("div", { class: "muted small" }, `Not present in any installed tool · last disk search ${ago(disc.scanned_at)}`)),
          h("button", { class: "btn primary", onclick: () => go("#/discover") }, "Review and bring back")))
      : h("div", { class: "card" }, h("div", { class: "row" },
          h("div", { class: "grow" }, h("h3", {}, "Every session found on disk is in an installed tool"),
            h("div", { class: "muted small" }, `Last disk search ${ago(disc.scanned_at)}`)),
          h("button", { class: "btn", onclick: () => go("#/discover") }, "Search again")));
  put(main, 
    h("div", { class: "page-head" }, h("div", { class: "grow" }, h("h1", {}, "Overview"),
      h("div", { class: "sub" }, `${plural(det.length, "agentic tool")} found on this machine · backups go to `, h("span", { class: "mono" }, o.backup_root)))),
    det.length ? null : h("div", { class: "card" }, h("h2", {}, "No supported tool found"), h("p", { class: "muted" }, "See Settings & tools for what is supported and where it is looked for.")),
    h("div", { class: "cards" }, det.map(toolCard)),
    h("div", { style: "margin-top:14px" }, discCard));
}

function toolCard(t) {
  const chips = t.states.filter((s) => t.counts[s.key]).map((s) =>
    h("button", { class: "chip", title: s.meaning, onclick: () => { S.filters[t.key] = { states: new Set([s.key]), flag: null, text: "" }; go(`#/tool/${t.key}`); } },
      h("span", { class: `sw dot-${s.style}` }), s.label, h("span", { class: "n" }, t.counts[s.key])));
  for (const [fk, f] of Object.entries(t.flags)) {
    if (t.flag_counts[fk]) chips.push(h("span", { class: `badge st-${f.style}`, title: f.meaning }, `${f.label} ${t.flag_counts[fk]}`));
  }
  return h("div", { class: "card tool-card" },
    h("h2", {}, h("a", { href: `#/tool/${t.key}` }, t.name), h("span", { class: "badge" }, t.key)),
    modeBox(t),
    h("div", { class: "stat-row" },
      h("div", { class: "stat" }, h("div", { class: "v" }, t.total), h("div", { class: "l" }, "sessions")),
      h("div", { class: "stat" }, h("div", { class: "v" }, human(t.size)), h("div", { class: "l" }, "on disk"))),
    h("div", { class: "chips" }, chips),
    h("div", { style: "margin-top:12px" }, findingsBox(t, { problemsOnly: true, ids: false })),
    h("div", { class: "row", style: "margin-top:12px" }, h("button", { class: "btn", onclick: () => go(`#/tool/${t.key}`) }, "Open sessions →")));
}

// --- tool page --------------------------------------------------------------------------

function filterOf(t) {
  if (!S.filters[t.key]) S.filters[t.key] = { states: null, flag: null, text: "" };
  return S.filters[t.key];
}
function defaultStates(t) { return new Set(t.states.filter((s) => s.listed).map((s) => s.key)); }

async function renderTool(main, key, params) {
  let t = tool(key);
  if (!t || !t.detected) { put(main, h("div", { class: "card" }, "This tool is not installed on this machine.")); return; }
  if (S.selTool !== key) { S.sel.clear(); S.selTool = key; }
  if (!S.sessions[key]) put(main, h("div", { class: "loading" }, `Reading ${t.name} sessions…`));
  const sessions = await loadSessions(key);
  t = tool(key);
  if (params.get("state")) { S.filters[key] = { states: new Set(params.get("state").split(",")), flag: null, text: "" }; history.replaceState(null, "", `#/tool/${key}`); }
  const f = filterOf(t);
  const states = f.states || defaultStates(t);

  const head = h("div", { class: "page-head" },
    h("div", { class: "grow" }, h("h1", {}, t.name, " ", h("span", { class: "badge" }, t.key)),
      h("div", { class: "sub small" }, t.locations.filter((l) => l.exists).map((l) =>
        h("span", { class: "loc" }, `${l.label}: `, h("a", { href: "#", class: "mono", onclick: (e) => { e.preventDefault(); reveal(l.path); } }, l.path))))),
    h("div", { class: "row" },
      t.capabilities.includes("backup") ? h("button", { class: "btn", onclick: () => backupDialog(t, null) }, "Back up all") : null,
      t.capabilities.includes("restore") ? h("button", { class: "btn", onclick: () => restoreDialog({ tool: t.key }) }, "Restore…") : null,
      t.capabilities.includes("clean") ? h("button", { class: "btn", onclick: () => runOp("clean", { tool: t.key }), title: "Finish clean-ups left by deletes made while the tool was running" }, "Clean up") : null,
      h("button", { class: "btn ghost", onclick: async () => { await loadSessions(key, true); render(); } }, "↻")));

  const counts = t.counts;
  const chip = (label, on, onclick, n, style, title) => h("button", { class: `chip ${on ? "on" : ""}`, onclick, title },
    style ? h("span", { class: `sw dot-${style}` }) : null, label, n !== undefined ? h("span", { class: "n" }, n) : null);
  const isDefault = !f.states;
  const allOn = !isDefault && t.states.every((s) => states.has(s.key));
  const chips = h("div", { class: "chips" },
    chip("Default", isDefault, () => { f.states = null; render(); }, undefined, null, "the states this tool normally shows"),
    chip("All", allOn, () => { f.states = new Set(t.states.map((s) => s.key)); render(); }, sessions.length),
    t.states.filter((s) => counts[s.key]).map((s) => chip(s.label, !isDefault && !allOn && states.has(s.key), () => {
      const cur = (isDefault || allOn) ? new Set() : new Set(states);
      if (cur.has(s.key)) cur.delete(s.key); else cur.add(s.key);
      f.states = cur.size ? cur : null;
      render();
    }, counts[s.key], s.style, s.meaning)),
    Object.entries(t.flags).filter(([fk]) => t.flag_counts[fk]).map(([fk, fl]) =>
      chip(fl.label, f.flag === fk, () => { f.flag = f.flag === fk ? null : fk; render(); }, t.flag_counts[fk], null, fl.meaning)));

  let shown = sessions.filter((s) => states.has(s.status) && (!f.flag || s.flags.includes(f.flag)));
  const srt = S.sort[key] || { key: "modified", asc: false };
  const val = { n: (s) => s.n, title: (s) => s.title.toLowerCase(), status: (s) => stateOf(t, s.status).label, steps: (s) => s.steps,
    modified: (s) => s.modified || "", size: (s) => s.size, workspace: (s) => (s.workspace_name || "").toLowerCase() }[srt.key];
  shown = [...shown].sort((a, b) => { const x = val(a), y = val(b); return (x < y ? -1 : x > y ? 1 : 0) * (srt.asc ? 1 : -1); });
  for (const id of [...S.sel]) if (!sessions.some((s) => s.id === id)) S.sel.delete(id);

  const search = h("input", { type: "search", placeholder: "Filter by title, id, workspace or prompt…", value: f.text });
  search.addEventListener("input", () => { f.text = search.value; renderToolTable(t, shown, sessions); });
  const toolbar = h("div", { class: "toolbar" }, search,
    t.capabilities.includes("search") ? h("button", { class: "btn", title: "Also search message contents and artifact files",
      onclick: () => go(`#/search?q=${encodeURIComponent(f.text || "")}&deep=1&tool=${key}`) }, "Search contents…") : null);

  const notShown = {};
  for (const s of sessions) if (!states.has(s.status)) notShown[s.status] = (notShown[s.status] || 0) + 1;
  const hiddenNote = Object.keys(notShown).length && isDefault
    ? h("div", { class: "muted small", style: "margin-top:8px" }, "Not shown: ",
        Object.entries(notShown).map(([k, n]) => `${n} ${stateOf(t, k).label}`).join(", "), " — ",
        h("a", { href: "#", onclick: (e) => { e.preventDefault(); f.states = new Set(t.states.map((s) => s.key)); render(); } }, "show all"))
    : null;

  const findings = findingsBox(t);
  const problems = (t.findings || []).filter((x) => x.level === "warn" || x.level === "error").length;
  put(main, head, modeBox(t),
    findings ? h("details", { class: "card", style: "margin-top:14px", open: problems ? true : null },
      h("summary", { style: "cursor:pointer;font-weight:600" }, `Health check — ${problems ? plural(problems, "problem") : "no problems"}`),
      h("div", { style: "margin-top:10px" }, findings)) : null,
    h("div", { style: "margin-top:16px" }, chips),
    toolbar,
    h("div", { id: "selbar-slot" }),
    h("div", { id: "table-slot" }),
    hiddenNote,
    legend(t, sessions.filter((s) => states.has(s.status))));
  renderToolTable(t, shown, sessions);
}

function legend(t, shown) {
  const present = new Set(shown.map((s) => s.status));
  const rows = t.states.filter((s) => present.has(s.key)).map((s) =>
    h("div", {}, h("span", { class: `badge st-${s.style}` }, s.label), " ", s.meaning, s.fix ? h("span", { class: "faint" }, ` — ${s.fix}`) : null));
  for (const [fk, fl] of Object.entries(t.flags)) if (shown.some((s) => s.flags.includes(fk))) rows.push(h("div", {}, h("span", { class: `badge st-${fl.style}` }, fl.label), " ", fl.meaning));
  return rows.length ? h("div", { class: "legend" }, rows) : null;
}

function renderToolTable(t, shownAll, sessions) {
  const f = filterOf(t);
  const q = f.text.trim().toLowerCase();
  const shown = q ? shownAll.filter((s) => [s.title, s.id, s.workspace, s.prompt_text].some((v) => v && v.toLowerCase().includes(q))) : shownAll;
  const srt = S.sort[t.key] || { key: "modified", asc: false };
  const sortBy = (k) => { S.sort[t.key] = { key: k, asc: srt.key === k ? !srt.asc : k === "title" || k === "workspace" }; render(); };
  const th = (k, label, cls) => h("th", { class: `sortable ${cls || ""} ${srt.key === k ? "sorted" + (srt.asc ? " asc" : "") : ""}`, onclick: () => sortBy(k) }, label);
  const allBox = h("input", { type: "checkbox", "aria-label": "Select all shown", checked: shown.length && shown.every((s) => S.sel.has(s.id)) });
  allBox.addEventListener("change", () => { for (const s of shown) allBox.checked ? S.sel.add(s.id) : S.sel.delete(s.id); renderToolTable(t, shownAll, sessions); });
  const rows = shown.map((s) => {
    const cb = h("input", { type: "checkbox", "aria-label": "Select", checked: S.sel.has(s.id) });
    cb.addEventListener("click", (e) => e.stopPropagation());
    cb.addEventListener("change", () => { cb.checked ? S.sel.add(s.id) : S.sel.delete(s.id); renderToolTable(t, shownAll, sessions); });
    const promptHit = q && !s.title.toLowerCase().includes(q) && s.prompt_text && s.prompt_text.toLowerCase().includes(q);
    return h("tr", { class: S.sel.has(s.id) ? "sel" : "", onclick: () => openDrawer(t.key, s.id) },
      h("td", { class: "cb" }, cb),
      h("td", { class: "num faint" }, s.n),
      h("td", {}, h("div", { class: "t-title" }, highlight(s.title, f.text.trim())),
        h("div", { class: "t-sub" }, s.short, s.workspace_name ? h("span", { class: "hide-narrow" }, ` · ${s.workspace_name}`) : null),
        promptHit ? h("div", { class: "hit" }, "prompt: ", highlight(snippet(s.prompt_text, q), f.text.trim())) : null),
      h("td", { class: "nowrap" }, stateBadge(t, s.status), " ", flagBadges(t, s.flags)),
      h("td", { class: "num hide-narrow" }, s.steps || "–"),
      h("td", { class: "nowrap small", title: fmtDate(s.modified) }, ago(s.modified)),
      h("td", { class: "num hide-narrow" }, human(s.size)));
  });
  const table = h("div", { class: "table-wrap" }, h("table", {},
    h("thead", {}, h("tr", {}, h("th", { class: "cb" }, allBox), th("n", "#", "num"), th("title", "Session"), th("status", "State"),
      th("steps", "Steps", "num hide-narrow"), th("modified", "Modified"), th("size", "Size", "num hide-narrow"))),
    h("tbody", {}, rows)),
    shown.length ? null : h("div", { class: "empty" }, sessions.length ? "No sessions match the filter." : "No sessions."));
  put($("#table-slot"), table);
  renderSelbar(t, sessions);
}

function snippet(text, q) {
  const i = text.toLowerCase().indexOf(q);
  const s = text.slice(Math.max(0, i - 50), i + q.length + 70).replace(/\s+/g, " ");
  return (i > 50 ? "…" : "") + s + "…";
}

function renderSelbar(t, sessions) {
  const slot = $("#selbar-slot");
  if (!slot) return;
  const sel = sessions.filter((s) => S.sel.has(s.id));
  if (!sel.length) { slot.replaceChildren(); return; }
  const can = (c) => t.capabilities.includes(c);
  const able = (op) => sel.filter((s) => s.ops.includes(op));
  const backupable = able("backup"), revivable = able("revive"), ghosts = able("purge-ghosts"), movable = able("move");
  put(slot, h("div", { class: "selbar" },
    h("b", {}, `${sel.length} selected`),
    can("backup") ? h("button", { class: "btn sm", disabled: !backupable.length, onclick: () => backupDialog(t, backupable.map((s) => s.id)) }, `Back up${backupable.length !== sel.length && backupable.length ? ` (${backupable.length})` : ""}`) : null,
    can("revive") ? h("button", { class: "btn sm", disabled: !revivable.length, onclick: () => runOp("revive", { tool: t.key, ids: revivable.map((s) => s.id) }) }, `${t.revive_label}${revivable.length ? ` (${revivable.length})` : ""}`) : null,
    can("purge-ghosts") && ghosts.length ? h("button", { class: "btn sm danger", onclick: () => confirmPurge(t, ghosts.map((s) => s.id)) }, `Purge ghost entries (${ghosts.length})`) : null,
    can("move") ? h("button", { class: "btn sm", disabled: !movable.length, onclick: () => moveDialog(t, movable) }, `Move${movable.length !== sel.length && movable.length ? ` (${movable.length})` : ""}…`) : null,
    can("delete") ? h("button", { class: "btn sm danger", onclick: () => confirmDelete(t, sel) }, "Delete…") : null,
    h("span", { class: "grow" }),
    h("button", { class: "btn sm ghost", onclick: () => { S.sel.clear(); render(); } }, "Clear")));
}

// --- session drawer -------------------------------------------------------------------

function closeDrawer() {
  S.drawer = null;
  const d = $("#drawer");
  d.classList.remove("open");
  d.setAttribute("aria-hidden", "true");
}

async function openDrawer(key, id, quiet) {
  const t = tool(key);
  const d = $("#drawer");
  S.drawer = { tool: key, id };
  if (!quiet) put(d, h("div", { class: "drawer-body" }, h("div", { class: "loading" }, "Loading…")));
  d.classList.add("open");
  d.setAttribute("aria-hidden", "false");
  let s;
  try { s = await api(`/api/tools/${key}/sessions/${id}`); }
  catch (e) {
    if (quiet) { closeDrawer(); return; }
    put(d, h("div", { class: "drawer-head" }, h("div", { class: "row" }, h("h2", { class: "grow" }, "Not available"),
      h("button", { class: "icon-btn", onclick: closeDrawer, "aria-label": "Close" }, "✕"))), h("div", { class: "drawer-body" }, h("p", { class: "muted" }, e.message)));
    return;
  }
  if (!S.drawer || S.drawer.id !== id) return;
  const can = (c) => t.capabilities.includes(c);
  const active = s.flags.includes("active");
  const has = (op) => can(op) && s.ops.includes(op);
  const openWith = s.rows.find((r) => r.label === "open with");
  const acts = h("div", { class: "row", style: "margin-top:10px" },
    has("backup") ? h("button", { class: "btn sm", onclick: () => backupDialog(t, [s.id]) }, "Back up") : null,
    has("revive") ? h("button", { class: "btn sm primary", onclick: () => runOp("revive", { tool: key, ids: [s.id] }) }, t.revive_label) : null,
    has("move") ? h("button", { class: `btn sm ${["stranded", "misplaced"].includes(s.status) ? "primary" : ""}`, onclick: () => moveDialog(t, [s], suggestedMove(s)) }, "Move…") : null,
    has("purge-ghosts") ? h("button", { class: "btn sm danger", onclick: () => confirmPurge(t, [s.id]) }, "Purge ghost entry") : null,
    can("delete") ? h("button", { class: "btn sm danger", disabled: !s.ops.includes("delete"), title: active ? "open in a running session" : null, onclick: () => confirmDelete(t, [s]) }, "Delete…") : null,
    openWith ? h("button", { class: "btn sm ghost", onclick: () => copy(openWith.value) }, "Copy open command") : null,
    h("button", { class: "btn sm ghost", onclick: () => copy(s.id) }, "Copy id"));

  const kv = (k, v) => [h("div", { class: "k" }, k), h("div", { class: "v" }, v)];
  const sizes = Object.entries(s.sizes).filter(([, v]) => v).map(([k, v]) => `${k} ${human(v)}`).join(" · ");
  const rows = [
    kv("tool", t.name), kv("id", h("span", { class: "mono" }, s.id)),
    kv("title from", s.title_source || "–"),
    kv("state", [stateBadge(t, s.status), " ", s.state.meaning]),
    s.flag_info.map((fl) => kv("flag", [h("span", { class: `badge st-${fl.style}` }, fl.label), " ", fl.meaning])),
    s.in_live_sidebar !== null ? kv("live sidebar", s.in_live_sidebar ? "yes" : "no") : null,
    kv("store", s.store || "–"), kv("steps", s.steps), kv("created", fmtDate(s.created)), kv("modified", `${fmtDate(s.modified)} (${ago(s.modified)})`),
    kv("workspace", s.workspace ? h("span", { class: "mono" }, s.workspace) : "–"),
    kv("size", sizes || "–"),
    s.rows.map((r) => r.label === "parent"
      ? kv("parent", h("a", { href: "#", class: "mono", onclick: (e) => { e.preventDefault(); openDrawer(key, r.value); } }, r.value))
      : kv(r.label, h("span", { class: r.label === "open with" ? "mono" : "" }, r.value))),
  ];

  const prompts = [...s.prompts].reverse();
  const promptBox = h("div", {});
  const showPrompts = (n) => put(promptBox, ...prompts.slice(0, n).map((p) =>
      h("div", { class: `prompt ${p.slash ? "slash" : ""}` }, p.time ? h("div", { class: "when" }, fmtDate(p.time)) : null, p.text)),
    prompts.length > n ? h("button", { class: "btn sm", onclick: () => showPrompts(prompts.length) }, `Show all ${prompts.length}`) : "");
  showPrompts(20);

  put(d, 
    h("div", { class: "drawer-head" },
      h("div", { class: "row" }, h("div", { class: "grow" }, h("h2", {}, s.title),
        h("div", { class: "row", style: "margin-top:6px" }, stateBadge(t, s.status), flagBadges(t, s.flags), h("span", { class: "mono faint" }, `${key}:${s.short}`))),
        h("button", { class: "icon-btn", onclick: closeDrawer, "aria-label": "Close" }, "✕")),
      acts),
    h("div", { class: "drawer-body" },
      s.fix ? h("div", { class: "callout" }, h("b", {}, "What to do: "), s.fix) : null,
      h("div", { class: "section" }, h("div", { class: "kv" }, rows)),
      s.paths.length ? h("div", { class: "section" }, h("h3", {}, "Files"), s.paths.map((p) =>
        h("div", { class: "pathrow" }, h("span", { class: "badge" }, p.kind), h("span", { class: "p" }, p.path),
          h("button", { class: "btn sm ghost", onclick: () => reveal(p.path) }, "Show")))) : null,
      h("div", { class: "section" }, h("h3", {}, "Backups"),
        s.backups.length ? s.backups.map((b) => h("div", { class: "pathrow" },
          h("span", { class: "p" }, b.name, h("div", { class: "faint" }, `${fmtDate(b.created_at || b.mtime)} · ${human(b.size)}`)),
          can("restore") ? h("button", { class: "btn sm", onclick: () => restoreDialog({ tool: key, paths: [b.path], lockPaths: true, force: !!s.store }) }, "Restore") : null,
          h("button", { class: "btn sm ghost", onclick: () => reveal(b.path) }, "Show")))
        : h("div", { class: "muted small" }, "No backup in ", h("span", { class: "mono" }, S.overview.backup_root), ".")),
      s.elsewhere.length ? h("div", { class: "section" }, h("h3", {}, "Also found at"), s.elsewhere.map((l) =>
        h("div", { class: "pathrow" }, h("span", { class: "badge" }, l.kind), h("span", { class: "p" }, l.path),
          h("button", { class: "btn sm ghost", onclick: () => reveal(l.path) }, "Show")))) : null,
      prompts.length ? h("div", { class: "section" }, h("h3", {}, `Typed prompts (${prompts.length}, newest first)`), promptBox) : null));
}

// --- dialogs ----------------------------------------------------------------------------

function targetList(sessions) {
  return h("ul", { class: "targets" }, sessions.map((s) => h("li", {}, h("span", { class: "mono" }, `${s.short || s.id.slice(0, 8)} `), s.title || "")));
}

function confirmDelete(t, sessions) {
  const del = (backup_first) => () => { S.sel.clear(); runOp("delete", { tool: t.key, ids: sessions.map((s) => s.id), backup_first }); };
  const active = sessions.filter((s) => (s.flags || []).includes("active"));
  modal({
    title: `Delete ${plural(sessions.length, "session")} from ${t.name}?`,
    body: h("div", {},
      h("p", {}, "Each session is removed everywhere: its files, the tool's list and every trace the tool keeps. ",
        "“Back up & delete” first writes a backup of each one into ",
        h("span", { class: "mono" }, `${S.overview.backup_root}\\${t.key}`),
        "; a session whose backup fails is not deleted."),
      targetList(sessions),
      active.length ? h("div", { class: "res bad" }, `${plural(active.length, "session")} is open in a running ${t.name} session and will be skipped.`) : null),
    actions: [{ label: "Cancel" },
      { label: "Delete without backup", kind: "danger", run: del(false) },
      { label: `Back up & delete ${sessions.length}`, kind: "danger solid", run: del(true) }],
  });
}

async function confirmPurge(t, ids) {
  const ok = await confirmBox(`Remove ${plural(ids.length, "broken entry", "broken entries")}?`,
    [h("p", {}, `These entries are listed by ${t.name} but their data no longer exists. Removing them only cleans the list; restore a backup instead if you still want the conversation.`),
      h("div", { class: "idlist mono small" }, ids.map((i) => i.slice(0, 8)).join(" "))], "Remove entries", "danger solid");
  if (ok) runOp("purge-ghosts", { tool: t.key, ids });
}

function backupDialog(t, ids) {
  const opt = (label, hint) => { const cb = h("input", { type: "checkbox" }); return [cb, h("label", { class: "chk" }, cb, label), hint ? h("div", { class: "hint" }, hint) : null]; };
  const [noRec, l1, h1] = t.backup_skip[0] ? opt(t.backup_skip[0], t.backup_skip[1]) : [{ checked: false }, null, null];
  const [versioned, l2, h2] = opt("Keep every version", "timestamped archives instead of one file per session");
  const [full, l3, h3] = opt("Re-archive unchanged sessions", "normally a session that has not changed since its last backup is skipped");
  const [fast, l4, h4] = opt("Faster, lighter compression");
  const out = h("input", { type: "text", class: "wide", placeholder: `${S.overview.backup_root}\\${t.key}` });
  modal({
    title: ids ? `Back up ${plural(ids.length, "session")}` : `Back up every ${t.name} session`,
    body: h("div", {},
      h("p", { class: "muted" }, t.backup_note || "Each session becomes one verified .agcm archive."),
      h("div", { class: "opts" }, l1, h1, l2, h2, l3, h3, l4, h4),
      h("div", { style: "margin-top:12px" }, h("div", { class: "small muted" }, "Folder (optional)"), out)),
    actions: [{ label: "Cancel" }, {
      label: "Start backup", kind: "primary",
      run: () => runOp("backup", { tool: t.key, ids: ids || [], all: !ids, no_recordings: noRec.checked, versioned: versioned.checked,
        full: full.checked, fast: fast.checked, output: out.value.trim() || null }),
    }],
  });
}

function suggestedMove(s) {
  const r = s.rows.find((x) => x.label === "project now at?");
  return r ? r.value : s.status === "misplaced" ? s.workspace : "";
}

function moveDialog(t, sessions, to) {
  const target = h("input", { type: "text", class: "wide", value: to || "", placeholder: "The folder the project lives in now" });
  const mem = h("input", { type: "checkbox", checked: true });
  const browser = fileBrowser((p) => { target.value = p; }, to || "");
  modal({
    title: `Move ${plural(sessions.length, "session")} to another project folder`, wide: true,
    body: h("div", {},
      h("p", { class: "muted" }, `${t.name} only offers a session from the folder it was started in. Moving files the session under the new folder, so it is offered there again.`),
      targetList(sessions),
      h("div", { class: "small muted", style: "margin-top:10px" }, "Move to"), target, browser,
      t.capabilities.includes("move-memory") ? h("div", { class: "opts" }, h("label", { class: "chk" }, mem, "Also move the project's memory"),
        h("div", { class: "hint" }, "only when no other session is left in the old project and the new one has no memory yet")) : null),
    actions: [{ label: "Cancel" }, {
      label: "Move", kind: "primary",
      run: () => {
        const dest = target.value.trim();
        if (!dest) { toast("Choose a folder", "Type it or pick it below", "bad"); return false; }
        S.sel.clear();
        runOp("move", { tool: t.key, ids: sessions.map((s) => s.id), to: dest, with_memory: mem.checked });
      },
    }],
  });
}

function retentionDialog(t, days) {
  const n = h("input", { type: "number", min: "1", step: "1", value: String(days || 365) });
  modal({
    title: `How long should ${t.name} keep sessions?`,
    body: h("div", {},
      h("p", {}, `${t.name} deletes a session by itself once it has not been used for this many days. This changes that one setting in its own settings file; nothing else in it changes.`),
      h("div", { class: "row" }, n, h("span", { class: "muted" }, "days after the last activity"))),
    actions: [{ label: "Cancel" }, {
      label: "Save", kind: "primary",
      run: () => {
        const v = parseInt(n.value, 10);
        if (!(v >= 1)) { toast("At least one day", "0 would make it delete every session", "bad"); return false; }
        runOp("retention", { tool: t.key, days: v });
      },
    }],
  });
}

function fileBrowser(onPick, start) {
  const box = h("div", { class: "browser" });
  const crumb = h("div", { class: "row small muted", style: "margin-top:8px" });
  const load = async (path) => {
    let d;
    try { d = await api(`/api/browse${path ? `?path=${encodeURIComponent(path)}` : ""}`); }
    catch (e) {
      if (path) return load("");
      put(box, h("div", { class: "empty" }, e.message));
      return;
    }
    put(crumb, h("button", { class: "btn sm ghost", onclick: () => load("") }, "Drives"),
      d.parent !== null && d.path ? h("button", { class: "btn sm ghost", onclick: () => load(d.parent) }, "↑ Up") : null,
      h("span", { class: "mono" }, d.path),
      d.path ? h("button", { class: "btn sm", onclick: () => onPick(d.path) }, "Use this folder") : null);
    put(box, ...(d.entries.length ? d.entries.map((e) => h("div", {
      class: "ent", onclick: () => (e.kind === "dir" ? load(e.path) : onPick(e.path)),
      ondblclick: () => e.kind === "dir" && onPick(e.path),
    }, e.kind === "dir" ? "📁" : "🗜", h("span", { class: "grow" }, e.name), e.size ? h("span", { class: "faint small" }, human(e.size)) : null))
      : [h("div", { class: "empty" }, "No folders or archives here")]));
  };
  load(start || "");
  return h("div", {}, crumb, box);
}

function restoreDialog({ tool: key, paths, lockPaths, force }) {
  const det = S.overview.tools.filter((t) => t.detected && t.capabilities.includes("restore"));
  const pathsBox = h("textarea", { rows: 3, placeholder: "One archive (.agcm / old .zip) or a folder of them per line" });
  pathsBox.value = (paths || []).join("\n");
  if (lockPaths) pathsBox.setAttribute("readonly", "");
  const target = h("select", {}, h("option", { value: "" }, "the tool each backup came from"),
    det.map((t) => h("option", { value: t.key, selected: t.key === key && !lockPaths ? true : null }, t.name)));
  if (key && lockPaths) target.value = key;
  const forceCb = h("input", { type: "checkbox", checked: !!force });
  const regCb = h("input", { type: "checkbox", checked: true });
  const browser = lockPaths ? null : fileBrowser((p) => {
    const cur = pathsBox.value.trim();
    pathsBox.value = cur ? `${cur}\n${p}` : p;
  }, S.overview.backup_root);
  modal({
    title: lockPaths && paths.length === 1 ? "Restore this backup" : "Restore backups", wide: !lockPaths,
    body: h("div", {},
      h("div", { class: "small muted" }, "Archives or folders"), pathsBox,
      browser,
      h("div", { class: "row", style: "margin-top:12px" }, h("span", { class: "small muted" }, "Restore into"), target),
      h("div", { class: "opts" },
        h("label", { class: "chk" }, forceCb, "Replace a session that already exists"),
        h("div", { class: "hint" }, "the replaced copy is kept in CLISessionManager_Backups\\_replaced"),
        h("label", { class: "chk" }, regCb, "Make it show up in the tool"),
        h("div", { class: "hint" }, "untick to only put the files back"))),
    actions: [{ label: "Cancel" }, {
      label: "Restore", kind: "primary",
      run: () => {
        const ps = pathsBox.value.split("\n").map((x) => x.trim()).filter(Boolean);
        if (!ps.length) { toast("Nothing to restore", "Pick an archive or a folder first", "bad"); return false; }
        runOp("restore", { paths: ps, tool: target.value || null, force: forceCb.checked, register: regCb.checked });
      },
    }],
  });
}

// --- search -----------------------------------------------------------------------------

async function renderSearch(main, params) {
  const q = params.get("q") || "";
  const deep = params.get("deep") === "1";
  const only = params.get("tool");
  const input = h("input", { type: "search", value: q, placeholder: "Search titles, ids, workspaces, prompts…", style: "flex:1;min-width:200px" });
  const deepCb = h("input", { type: "checkbox", checked: deep });
  const toolSel = h("select", {}, h("option", { value: "" }, "every tool"),
    S.overview.tools.filter((t) => t.detected).map((t) => h("option", { value: t.key, selected: t.key === only ? true : null }, t.name)));
  const submit = (e) => { e && e.preventDefault(); go(`#/search?q=${encodeURIComponent(input.value.trim())}${deepCb.checked ? "&deep=1" : ""}${toolSel.value ? `&tool=${toolSel.value}` : ""}`); };
  const form = h("form", { class: "toolbar", onsubmit: submit }, input, toolSel, h("label", { class: "chk", title: "Also search message contents and artifact files (slower)" }, deepCb, "message contents & artifacts"),
    h("button", { class: "btn primary", type: "submit" }, "Search"));
  const out = h("div", {});
  put(main, h("div", { class: "page-head" }, h("h1", {}, "Search")), form, out);
  if (!q) { put(out, h("div", { class: "muted" }, "Type something to search for.")); input.focus(); return; }
  const key = `${q}\u0000${deep}\u0000${only || ""}`;
  if (S.search && S.search.key === key) return showHits(out, S.search.job, q);
  const prog = h("div", { class: "card" }, h("div", { class: "muted" }, deep ? "Searching message contents and artifacts…" : "Searching…"), h("div", { class: "bar indet" }, h("i")));
  put(out, prog);
  const job = await runOp("search", { query: q, deep, tools: only ? [only] : null }, {
    progress: (j) => { const bar = prog.querySelector(".bar"); if (j.total) { bar.classList.remove("indet"); bar.firstChild.style.width = `${(100 * j.done / j.total).toFixed(0)}%`; } },
  });
  if (!job) { put(out, h("div", { class: "muted" }, "Search failed.")); return; }
  S.search = { key, job };
  if (route().name === "search") showHits(out, job, q);
}

function showHits(out, job, q) {
  if (job.status === "failed") { put(out, h("div", { class: "res bad" }, job.error)); return; }
  const hits = job.data.hits;
  if (!hits.length) {
    put(out, h("div", { class: "card" }, "No matches.", job.data.deep ? "" : " Tick “message contents & artifacts” to search inside conversations too."));
    return;
  }
  const byTool = {};
  for (const s of hits) (byTool[s.tool] = byTool[s.tool] || []).push(s);
  put(out, h("div", { class: "muted", style: "margin-bottom:10px" }, `${plural(hits.length, "session")} match`),
    ...Object.entries(byTool).map(([k, list]) => {
      const t = tool(k);
      return h("div", { class: "card" }, h("h2", {}, t.name, " ", h("span", { class: "badge" }, k)),
        h("div", { class: "table-wrap" }, h("table", {}, h("tbody", {}, list.map((s) => h("tr", { onclick: () => openDrawer(k, s.id) },
          h("td", { class: "num faint" }, s.n),
          h("td", {}, h("div", { class: "t-title" }, highlight(s.title, q)), h("div", { class: "t-sub" }, s.short, s.workspace_name ? ` · ${s.workspace_name}` : ""),
            s.hits.filter((x) => x.where !== "title").slice(0, 4).map((x) => h("div", { class: "hit" }, h("b", {}, `${x.where}: `), highlight(x.snippet, q)))),
          h("td", { class: "nowrap" }, stateBadge(t, s.status), " ", flagBadges(t, s.flags)),
          h("td", { class: "nowrap small" }, ago(s.modified))))))));
    }));
}

// --- discover ---------------------------------------------------------------------------

async function renderDiscover(main) {
  put(main, h("div", { class: "loading" }, "Loading the last disk search…"));
  const d = await api("/api/discovery");
  S.discovery = d;
  const roots = h("textarea", { rows: 3 });
  roots.value = (d.summary ? d.summary.roots : d.default_roots).join("\n");
  const allDrives = h("input", { type: "checkbox" });
  const scanBtn = h("button", { class: "btn primary" }, d.summary ? "Search again" : "Search the disks");
  scanBtn.addEventListener("click", async () => {
    scanBtn.disabled = true;
    await runOp("discover", { roots: roots.value.split("\n").map((x) => x.trim()).filter(Boolean), all_drives: allDrives.checked });
    S.overview = await api("/api/overview");
    if (route().name === "discover") render();
  });
  const det = S.overview.tools.filter((t) => t.detected && t.capabilities.includes("restore"));
  const summary = d.summary;
  const groups = (d.elsewhere || []).map((g) => {
    const sel = h("select", {}, det.map((t) => h("option", { value: t.key, selected: t.key === (g.tool || "ide") ? true : null }, t.name)));
    const bring = () => {
      const tkey = sel.value;
      if (g.kind === "backups") restoreDialog({ tool: tkey, paths: g.paths, lockPaths: true });
      else confirmBox(`Import ${plural(g.sessions.length, "session")} into ${tool(tkey).name}?`,
        [h("p", {}, "They are copied from ", h("span", { class: "mono" }, g.folder), " through a verified temporary archive. The source folder is not changed."),
          targetList(g.sessions.map((s) => ({ id: s.id, title: s.label === s.id ? "" : s.label })))], "Import", "primary")
        .then((ok) => ok && runOp("import", { tool: tkey, dir: g.folder, ids: g.sessions.map((s) => s.id) }));
    };
    return h("div", { class: "card" },
      h("div", { class: "row" }, h("span", { class: "badge st-yellow" }, g.kind), h("b", { class: "mono break grow" }, g.folder),
        h("button", { class: "btn sm ghost", onclick: () => reveal(g.folder) }, "Show")),
      h("div", { class: "row", style: "margin-top:8px" }, h("span", {}, plural(g.sessions.length, "session")),
        g.origin_known ? h("span", { class: "muted small" }, `from ${g.tool}`) : h("span", { class: "muted small" }, "origin unknown — pick the tool"),
        h("span", { class: "grow" }), h("span", { class: "small muted" }, "into"), sel,
        h("button", { class: "btn primary sm", onclick: bring }, g.kind === "backups" ? "Restore…" : "Import…")),
      h("details", { class: "ids" }, h("summary", {}, "sessions"), h("div", { class: "idlist" }, g.sessions.map((s) => h("div", {}, `${s.id.slice(0, 8)}  ${s.label === s.id ? "" : s.label}`)))));
  });
  put(main, 
    h("div", { class: "page-head" }, h("div", { class: "grow" }, h("h1", {}, "Discover"),
      h("div", { class: "sub" }, "Searches your disks for Antigravity-style data folders (the installed tools' own and stray copies) and for backup archives."))),
    h("div", { class: "card" },
      summary ? h("div", { class: "muted small", style: "margin-bottom:10px" },
        `Last search ${ago(summary.scanned_at)} (${fmtDate(summary.scanned_at)}): ${Number(summary.folders).toLocaleString()} folders in ${summary.seconds} s`) : null,
      h("div", { class: "small muted" }, "Folders to search (one per line; default: your home folder and every other fixed drive)"), roots,
      h("div", { class: "row", style: "margin-top:10px" }, h("label", { class: "chk" }, allDrives, "Also walk the whole system drive"), h("span", { class: "grow" }), scanBtn)),
    summary ? h("h2", { style: "margin-top:22px" }, summary.missing ? `${plural(summary.missing, "session")} not in any installed tool` : "Nothing missing") : null,
    summary && !summary.missing ? h("div", { class: "muted" }, "Every session found on disk is present in an installed tool.") : null,
    ...groups,
    d.locations && d.locations.length ? h("h2", { style: "margin-top:22px" }, "Everything found") : null,
    d.locations && d.locations.length ? h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", {}, "Kind"), h("th", {}, "Tool"), h("th", { class: "num" }, "Sessions"), h("th", {}, "Path"), h("th", {}))),
      h("tbody", {}, d.locations.map((l) => h("tr", { onclick: () => reveal(l.path) },
        h("td", {}, h("span", { class: `badge ${l.kind === "stray copy" ? "st-yellow" : l.kind === "backups" ? "st-blue" : "st-green"}` }, l.kind)),
        h("td", {}, l.tool || (l.guess ? `${l.guess}?` : "–")),
        h("td", { class: "num" }, l.count, l.partial ? h("span", { class: "faint" }, ` +${l.partial} partial`) : null),
        h("td", { class: "mono small break" }, l.path),
        h("td", {}, h("button", { class: "btn sm ghost" }, "Show"))))))) : null);
}

// --- backups ----------------------------------------------------------------------------

async function renderBackups(main) {
  if (!S.backups) {
    put(main, h("div", { class: "loading" }, "Reading backups…"));
    S.backups = await api("/api/backups");
  }
  const b = S.backups;
  const f = S.backupFilter || (S.backupFilter = { text: "", missing: false });
  const q = f.text.trim().toLowerCase();
  let list = b.archives.filter((a) => (!f.missing || !a.present_in.length) && (!q || [a.title, a.id, a.name].some((v) => v && v.toLowerCase().includes(q))));
  for (const p of [...S.backupSel]) if (!b.archives.some((a) => a.path === p)) S.backupSel.delete(p);
  const sel = b.archives.filter((a) => S.backupSel.has(a.path));
  const text = h("input", { type: "search", placeholder: "Filter by title or id…", value: f.text });
  text.addEventListener("change", () => { f.text = text.value; render(); });
  text.addEventListener("keyup", (e) => { if (e.key === "Enter") { f.text = text.value; render(); } });
  const missing = h("input", { type: "checkbox", checked: f.missing });
  missing.addEventListener("change", () => { f.missing = missing.checked; render(); });
  const allBox = h("input", { type: "checkbox", checked: list.length && list.every((a) => S.backupSel.has(a.path)) });
  allBox.addEventListener("change", () => { for (const a of list) allBox.checked ? S.backupSel.add(a.path) : S.backupSel.delete(a.path); render(); });
  const missingCount = b.archives.filter((a) => !a.present_in.length).length;
  put(main, 
    h("div", { class: "page-head" }, h("div", { class: "grow" }, h("h1", {}, "Backups"),
      h("div", { class: "sub" }, `${plural(b.archives.length, "archive")}, ${human(b.total)} in `,
        h("a", { href: "#", class: "mono", onclick: (e) => { e.preventDefault(); reveal(b.root); } }, b.root),
        " · ", h("a", { href: "#/settings" }, "change"))),
      h("div", { class: "row" },
        h("button", { class: "btn", onclick: () => restoreDialog({}) }, "Restore from anywhere…"),
        h("button", { class: "btn", disabled: !b.archives.length, onclick: () => runOp("verify", { paths: b.archives.map((a) => a.path) }) }, "Verify all"),
        h("button", { class: "btn ghost", onclick: () => { S.backups = null; render(); } }, "↻"))),
    missingCount ? h("div", { class: "callout", style: "margin-bottom:12px" }, `${plural(missingCount, "backup")} hold sessions that are not in any installed tool. `,
      h("a", { href: "#", onclick: (e) => { e.preventDefault(); f.missing = true; render(); } }, "Show them")) : null,
    h("div", { class: "toolbar" }, text, h("label", { class: "chk" }, missing, "only sessions missing from every tool")),
    sel.length ? h("div", { class: "selbar" }, h("b", {}, `${sel.length} selected`),
      h("button", { class: "btn sm primary", onclick: () => restoreDialog({ paths: sel.map((a) => a.path), lockPaths: true }) }, "Restore…"),
      h("button", { class: "btn sm", onclick: () => runOp("verify", { paths: sel.map((a) => a.path) }) }, "Verify"),
      h("span", { class: "grow" }), h("button", { class: "btn sm ghost", onclick: () => { S.backupSel.clear(); render(); } }, "Clear")) : null,
    h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", { class: "cb" }, allBox), h("th", {}, "Session"), h("th", {}, "From"), h("th", {}, "Backed up"),
        h("th", { class: "num hide-narrow" }, "Size"), h("th", {}, "In tools"), h("th", {}))),
      h("tbody", {}, list.map((a) => {
        const cb = h("input", { type: "checkbox", checked: S.backupSel.has(a.path) });
        cb.addEventListener("click", (e) => e.stopPropagation());
        cb.addEventListener("change", () => { cb.checked ? S.backupSel.add(a.path) : S.backupSel.delete(a.path); render(); });
        return h("tr", { class: S.backupSel.has(a.path) ? "sel" : "", onclick: () => a.present_in.length ? openDrawer(a.present_in[0], a.id) : restoreDialog({ paths: [a.path], lockPaths: true }) },
          h("td", { class: "cb" }, cb),
          h("td", {}, h("div", { class: "t-title" }, a.title || a.name), h("div", { class: "t-sub" }, (a.id || "").slice(0, 8), a.error ? h("span", { style: "color:var(--red)" }, ` · ${a.error}`) : null)),
          h("td", {}, a.source || a.folder),
          h("td", { class: "nowrap small", title: fmtDate(a.created_at || a.mtime) }, ago(a.created_at || a.mtime)),
          h("td", { class: "num hide-narrow" }, human(a.size)),
          h("td", {}, a.present_in.length ? a.present_in.map((k) => h("span", { class: "badge st-green" }, k)) : h("span", { class: "badge st-yellow" }, "missing")),
          h("td", { class: "nowrap" },
            h("button", { class: "btn sm", onclick: (e) => { e.stopPropagation(); restoreDialog({ paths: [a.path], lockPaths: true, tool: a.present_in.length ? a.present_in[0] : null, force: !!a.present_in.length }); } }, "Restore"),
            h("button", { class: "btn sm ghost", onclick: (e) => { e.stopPropagation(); reveal(a.path); } }, "Show")));
      }))),
      list.length ? null : h("div", { class: "empty" }, b.archives.length ? "No backups match." : "No backups yet. Use “Back up” on a tool page.")));
}

// --- activity / settings ----------------------------------------------------------------

async function renderActivity(main) {
  const { jobs } = await api("/api/jobs");
  put(main, h("div", { class: "page-head" }, h("div", { class: "grow" }, h("h1", {}, "Activity"),
    h("div", { class: "sub" }, "Operations run since CLISessionManager started. Click one to see its results.")),
    h("button", { class: "btn ghost", onclick: render }, "↻")),
  jobs.length ? h("div", { class: "table-wrap" }, h("table", {},
    h("thead", {}, h("tr", {}, h("th", {}, "Operation"), h("th", {}, "Status"), h("th", {}, "Results"), h("th", {}, "Started"))),
    h("tbody", {}, jobs.map((j) => h("tr", { onclick: async () => showJob(await api(`/api/jobs/${j.id}`)) },
      h("td", {}, j.title, j.text ? h("div", { class: "t-sub" }, j.text) : null),
      h("td", {}, h("span", { class: `badge ${j.status === "done" ? (j.failed ? "st-yellow" : "st-green") : j.status === "failed" ? "st-red" : "st-blue"}` }, j.status)),
      h("td", { class: "small" }, j.ok + j.failed ? `${j.ok} ok${j.failed ? `, ${j.failed} failed` : ""}` : (j.error || "–")),
      h("td", { class: "nowrap small" }, fmtDate(j.created * 1000)))))))
    : h("div", { class: "card muted" }, "Nothing has run yet."));
}

function renderSettings(main) {
  const o = S.overview;
  const root = h("input", { type: "text", class: "wide", value: o.backup_root });
  const save = async () => {
    try {
      const r = await api("/api/settings", { backup_root: root.value });
      toast("Backup folder changed", r.backup_root, "ok");
      S.backups = null; S.sessions = {};
      await loadOverview();
      render();
    } catch (e) { toast("Cannot use that folder", e.message, "bad"); }
  };
  put(main, 
    h("div", { class: "page-head" }, h("h1", {}, "Settings & tools")),
    h("div", { class: "card" }, h("h2", {}, "Backup folder"),
      h("p", { class: "muted small" }, "Where backups are written and looked for (one sub-folder per tool). Applies until CLISessionManager is restarted; start it with --backup-root to make it permanent."),
      h("div", { class: "row" }, h("div", { class: "grow" }, root), h("button", { class: "btn primary", onclick: save }, "Use this folder"))),
    h("div", { class: "card" }, h("h2", {}, "Supported tools"),
      h("p", { class: "muted small" }, "Every tool is handled by its own provider, with its own vocabulary of states: a state such as “hidden” only exists for tools that can hide sessions."),
      h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, h("th", {}, "Tool"), h("th", {}, "Installed"), h("th", {}, "Where"), h("th", {}, "States"), h("th", {}, "Operations"))),
        h("tbody", {}, o.tools.map((t) => h("tr", { style: "cursor:default" },
          h("td", {}, h("b", {}, t.name), h("div", { class: "t-sub" }, [t.key, ...t.aliases].join(", "))),
          h("td", {}, t.detected ? h("span", { class: "badge st-green" }, "yes") : h("span", { class: "badge" }, "no")),
          h("td", { class: "small" }, t.locations.map((l) => h("div", {}, h("span", { class: "muted" }, `${l.label}: `), h("span", { class: "mono break" }, l.path)))),
          h("td", {}, t.states.map((s) => [h("span", { class: `badge st-${s.style}`, title: s.meaning }, s.label), " "])),
          h("td", { class: "small" }, t.capabilities.join(", ")))))))),
    h("div", { class: "card" }, h("h2", {}, "About"),
      h("p", { class: "muted small" }, `CLISessionManager ${VERSION}. Runs only on this computer (127.0.0.1); nothing is sent anywhere. `,
        "Deleting never makes a backup unless you tick “Write a backup of each one first”. Reading never changes any file."),
      h("button", { class: "btn danger", onclick: quit }, "Stop CLISessionManager")));
}

// --- top bar ------------------------------------------------------------------------------

async function quit() {
  if (!(await confirmBox("Stop CLISessionManager?", [h("p", {}, "The local server stops and this page stops working. Start CLISessionManager again to come back.")], "Stop", "danger solid"))) return;
  try { await api("/api/quit", {}); } catch (e) { /* already gone */ }
  put(document.body, h("div", { class: "card", style: "max-width:480px;margin:80px auto" }, h("h2", {}, "CLISessionManager has stopped"), h("p", { class: "muted" }, "You can close this tab.")));
}

function applyTheme(mode) {
  if (mode === "light" || mode === "dark") document.documentElement.dataset.theme = mode;
  else delete document.documentElement.dataset.theme;
}

$("#global-search").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = $("#global-q").value.trim();
  if (q) go(`#/search?q=${encodeURIComponent(q)}${$("#global-deep").checked ? "&deep=1" : ""}`);
});
$("#refresh-btn").addEventListener("click", async () => {
  const b = $("#refresh-btn");
  b.disabled = true;
  try { await loadOverview(true); S.search = null; await render(); toast("Refreshed", "every tool was scanned again", "ok", 2500); }
  catch (e) { toast("Refresh failed", e.message, "bad"); }
  b.disabled = false;
});
$("#theme-btn").addEventListener("click", () => {
  const order = ["auto", "light", "dark"];
  const next = order[(order.indexOf(store("clisessionmanager-theme") || "auto") + 1) % 3];
  store("clisessionmanager-theme", next);
  applyTheme(next);
  toast(`Theme: ${next}`, "", "ok", 1500);
});
$("#quit-btn").addEventListener("click", quit);
$("#nav-toggle").addEventListener("click", () => $("#sidenav").classList.toggle("open"));
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#modal-root").firstChild && S.drawer) closeDrawer();
  if (e.key === "/" && !/^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName)) { e.preventDefault(); $("#global-q").focus(); }
});

applyTheme(store("clisessionmanager-theme"));
render();
