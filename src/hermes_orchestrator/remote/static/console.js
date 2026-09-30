// INFRA-560: the Jo dashboard, ported from the approved north-star mockup
// (recovery-notes/dashboard-north-star-2026-09-15/mockup/index.html).
//
// The page (templates/console.html) is a thin shell: this script reads
// every fact from the JSON endpoints below and renders the mockup's views
// from them. A fact that cannot be read renders as "Unavailable (reason)"
// -- never as sample data. The mockup's prototype controls (advance demo,
// simulate interruption/replacement, reset, sample activity) are gone.
//
//   GET  /dashboard/snapshot.json            work graph (polled)
//   GET  /dashboard/api/board?project=KEY    pulse, delivery, seats
//   GET  /dashboard/api/explain/ISSUE        next action, delivery facts
//   GET  /dashboard/api/tasks/KEY/ISSUE/evidence  evidence, attempts, history
//   GET  /dashboard/api/status               workers, queue, resources
//   GET  /dashboard/api/profile-rollout      development profile
//   GET  /dashboard/api/projects             project registry
//   GET  /dashboard/api/projects/KEY/archive-preview
//   GET  /dashboard/api/jobs                 background jobs (INFRA-559)
//   GET  /dashboard/api/csrf                 write token (projects and tasks)
//   POST /dashboard/api/projects[/KEY/start|archive|restore]
//   POST /dashboard/api/projects/operations/ID/resume
//   POST /dashboard/api/tasks/*              (task_editor.js)
//
// INFRA-565: a project with more than FRONTIER_MIN_TASKS tasks opens on
// its frontier -- a Ready pool of not-started work with no unfinished
// prerequisite, the unfinished graph with done prerequisites collapsed
// into "✓ N done" chips, and a History lens of finished work in
// completion order (each task's projection ``completed_at``).
//
// The page's CSP forbids style attributes, so geometry is set through
// element.style after the markup is inserted, never in the markup.
(function () {
  "use strict";

  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s === null || s === undefined ? "" : s).replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const POLL_MS = 2500;
  const FACTS_MS = 10000;

  function readJSON(id) {
    const node = document.getElementById(id);
    if (!node) return null;
    try { return JSON.parse(node.textContent); } catch (error) { return null; }
  }

  const CONFIG = readJSON("dashboard-config") || {};

  // ---- state --------------------------------------------------------------
  let snapshot = null;
  let snapshotError = null;
  let snapshotKey = "";
  let offline = false;
  let view = "work";
  let projectKey = "";
  let selected = "";
  let lens = "graph";
  let zoom = 1;
  let query = "";
  let pendingRender = false;
  // INFRA-565 scale aids: "auto" shows the frontier at scale, "all" the
  // whole graph; a focused task shows its two-step neighbourhood.
  let graphMode = "auto";
  let focusId = "";
  const filters = { state: "", priority: "", milestone: "" };
  const expandedDone = new Set();
  // The project the filters and expanded chips belong to: both are
  // cleared when the rendered project changes, whichever path changed it.
  let scopedProject = "";
  const openSections = new Set();
  const facts = { board: {}, explain: {}, evidence: {}, status: null, rollout: null, projects: null, preview: {} };

  // ---- fetching -----------------------------------------------------------
  // Every /dashboard/api refusal names its reason in ``code`` (the
  // console's ``_json_error`` and the project routes' ``_json_refused``
  // share that key), so one field is read here.
  function getJSON(url) {
    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then((response) => response.json().catch(() => null).then((body) => {
        if (!response.ok) {
          throw { code: (body && body.code) || "http_" + response.status, status: response.status };
        }
        return body;
      }), () => { throw { code: "offline" }; });
  }

  // One cached read per fact: {data, error, at, inflight}. ``then`` runs
  // after every settle so the view that needs it can refresh in place.
  function load(bucket, key, url, then, maxAge) {
    const entry = bucket[key] || (bucket[key] = { data: null, error: null, at: 0, inflight: false });
    if (entry.inflight || (entry.at && Date.now() - entry.at < (maxAge || FACTS_MS))) return entry;
    entry.inflight = true;
    getJSON(url).then((data) => { entry.data = data; entry.error = null; }, (error) => {
      entry.error = (error && error.code) || "unavailable";
    }).finally(() => {
      entry.inflight = false;
      entry.at = Date.now();
      if (then) then();
    });
    return entry;
  }

  function loadOne(name, url, then) { return load(facts, name, url, then); }

  function newKey() {
    if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
    return "k" + Date.now().toString(36) + Math.random().toString(36).slice(2);
  }

  // The one place that names where every write's x-csrf-token comes from:
  // the console's /dashboard/api/csrf token verifies on both the task and
  // the project JSON APIs. The page's config carries the first token; a
  // lapsed one is refreshed once and the write resent.
  const CSRF_URL = "/dashboard/api/csrf";
  let csrf = CONFIG.csrf || null;
  function refreshCsrf() {
    return getJSON(CSRF_URL).then((body) => { csrf = body && body.csrf; return csrf; });
  }

  function postJSON(url, body, retried) {
    const token = csrf ? Promise.resolve(csrf) : refreshCsrf().catch(() => "");
    return token.then((value) => fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json", "X-CSRF-Token": value || "" },
      body: JSON.stringify(body),
    })).then((response) => response.json().catch(() => null).then((data) => {
      if (response.status === 403 && data && data.code === "csrf_rejected" && !retried) {
        csrf = null;
        return postJSON(url, body, true);
      }
      if (!response.ok) {
        throw {
          code: (data && data.code) || "http_" + response.status,
          message: data && data.message,
        };
      }
      return data;
    }), (error) => { throw error && error.code ? error : { code: "offline" }; });
  }

  // ---- facts helpers ------------------------------------------------------
  function unavailable(reason) {
    return '<span class="unavailable">Unavailable' + (reason ? " (" + esc(reason) + ")" : "") + "</span>";
  }
  function pending(entry) { return !entry || (!entry.data && !entry.error); }
  function loading() { return '<span class="muted">Loading…</span>'; }
  function factOr(entry, fn, label) {
    const wrap = (html) => (label ? '<p class="fact-line">' + esc(label) + " " + html + "</p>" : html);
    if (!entry || (!entry.data && !entry.error)) return wrap(loading());
    if (entry.error) return wrap(unavailable(entry.error));
    return fn(entry.data);
  }
  function first(list) { return list && list.length ? list[0] : null; }
  function last(list) { return list && list.length ? list[list.length - 1] : null; }

  // A project's ``operations`` arrive NEWEST FIRST (``ProjectRegistry.
  // operations_for`` orders by created_at DESC), so the latest is the
  // first entry. Resume only re-drives an accepted ``start_workers``
  // (the registry refuses any other kind), so the Resume action targets
  // the newest such operation, whatever the latest operation is.
  function operationFacts(operations) {
    const list = operations || [];
    return {
      latest: first(list),
      resumable: list.find((op) => op && op.kind === "start_workers" && op.state === "accepted") || null,
    };
  }
  function when(value) {
    if (!value) return "";
    const date = new Date(value);
    if (isNaN(date)) return String(value);
    const seconds = Math.round((Date.now() - date.getTime()) / 1000);
    if (seconds < 60) return "just now";
    if (seconds < 3600) return Math.round(seconds / 60) + "m ago";
    if (seconds < 86400) return Math.round(seconds / 3600) + "h ago";
    return date.toISOString().slice(0, 10);
  }
  function age(seconds) {
    if (seconds === null || seconds === undefined) return "";
    if (seconds < 60) return Math.round(seconds) + "s";
    if (seconds < 3600) return Math.round(seconds / 60) + "m";
    return Math.round(seconds / 3600) + "h";
  }

  // ---- work model ---------------------------------------------------------
  // Every final state the shared projection emits
  // (project_work_graph.build_graph): "ready" is a planned node whose
  // prerequisites are done, "review" an issue or returned packet in review.
  const WORK_NODE_STATES = ["planned", "ready", "running", "review", "blocked", "done", "cancelled"];

  // The closed display vocabulary for a work node's state. "done" and
  // "cancelled" are DISTINCT buckets (INFRA-565 correction): only "done"
  // is satisfied work that collapses into a done chip and into History;
  // "cancelled" is its own bucket so a cancelled prerequisite is never
  // drawn or counted as if it were satisfied.
  function displayState(task) {
    const state = task.state;
    if (WORK_NODE_STATES.indexOf(state) === -1) return "unknown";
    if (state === "running") return "running";
    if (state === "review") return "review";
    if (state === "done") return "done";
    if (state === "cancelled") return "cancelled";
    if (state === "blocked") return "blocked";
    // The projection's "ready" is always Ready; a "planned" node is Ready
    // once dispatch-eligible, Waiting once its prerequisites are done.
    if (state === "ready") return "ready";
    if (task.dispatch_eligible) return "ready";
    if (task.dependency_ready) return "waiting";
    return "blocked";
  }

  function projects() { return (snapshot && snapshot.projects) || []; }
  function getProject(key) { return projects().find((p) => p.project_key === key) || null; }
  function currentProject() { return getProject(projectKey) || projects()[0] || null; }

  function index() {
    const byId = {};
    projects().forEach((p) => (p.tasks || []).forEach((t) => {
      byId[t.task_id] = { task: t, project: p };
      (t.aliases || []).forEach((alias) => { if (!byId[alias]) byId[alias] = { task: t, project: p }; });
      if (t.issue_id && !byId[t.issue_id]) byId[t.issue_id] = { task: t, project: p };
    }));
    return byId;
  }
  let byId = {};
  function getTask(id) { return byId[id] ? byId[id].task : null; }
  function projectOf(id) { return byId[id] ? byId[id].project : null; }
  function prereqs(t) { return (t.prerequisites || []).map(getTask).filter(Boolean); }

  const reviewSets = new WeakMap();
  function reviewIds(key) {
    const board = facts.board[key];
    const data = board && board.data;
    if (!data) return new Set();
    if (!reviewSets.has(data)) {
      const sections = data.board && data.board.sections;
      reviewSets.set(data, new Set(((sections && sections.in_review) || []).map((row) => row.issue_id)));
    }
    return reviewSets.get(data);
  }

  // Mockup vocabulary: [state class, label]. An unknown state is shown
  // as such but is not "attention": it never counts toward the pulse.
  function stateOf(t) {
    const d = displayState(t);
    if (d === "running") {
      const p = projectOf(t.task_id);
      if (p && t.issue_id && reviewIds(p.project_key).has(t.issue_id)) return ["review", "In review"];
      return ["working", "Building"];
    }
    if (d === "review") return ["review", "In review"];
    if (d === "ready") return ["planned", "Ready"];
    if (d === "waiting") return ["waiting", "Waiting"];
    if (d === "done") return ["done", "Done"];
    if (d === "cancelled") return ["cancelled", "Cancelled"];
    if (d === "blocked" && t.state !== "blocked") return ["waiting", "Waiting on prerequisites"];
    if (d === "blocked") return ["attention", "Needs attention"];
    return ["unknown", "Unknown state"];
  }

  function taskLabel(t) { return t.title || t.issue_id || t.task_id; }
  function matches(t) {
    if (filters.state && stateOf(t)[0] !== filters.state) return false;
    if (filters.priority && String(t.priority) !== filters.priority) return false;
    if (filters.milestone && !(t.plan && t.plan.milestone === filters.milestone)) return false;
    if (!query) return true;
    return (taskLabel(t) + " " + (t.issue_id || "") + " " + t.task_id).toLowerCase().indexOf(query.toLowerCase()) !== -1;
  }

  // ---- INFRA-565: pool, frontier and history ------------------------------
  const FRONTIER_MIN_TASKS = 40;
  function isDone(t) { return t.state === "done"; }
  function isCancelled(t) { return t.state === "cancelled"; }
  // Terminal: never unfinished frontier work, never eligible for the
  // pool. "done" and "cancelled" are still DISTINCT buckets past this
  // point (correction 326455ef) -- only "done" collapses into a done
  // chip and into History; a cancelled task is never drawn at all
  // (INFRA-609): it lives in the collapsed Cancelled section below the
  // workspace, and no live task is ever drawn waiting on it.
  function finished(t) { return isDone(t) || isCancelled(t); }
  // The Ready pool: not started, and no unfinished prerequisite -- the
  // projection's own ``dependency_ready``, the fact ``harness board``
  // sorts a queued issue into "Queued (ready)" by (and dispatch picks
  // from). It enters the graph once it starts or gains an unfinished
  // prerequisite.
  function inPool(t) { return (t.state === "planned" || t.state === "ready") && t.dependency_ready === true; }
  function atScale(p) { return graphMode === "auto" && (p.tasks || []).length > FRONTIER_MIN_TASKS; }
  function byPriority(a, b) {
    const pa = a.priority === null || a.priority === undefined ? 99 : a.priority;
    const pb = b.priority === null || b.priority === undefined ? 99 : b.priority;
    return pa - pb || (a.task_id < b.task_id ? -1 : a.task_id > b.task_id ? 1 : 0);
  }
  // A stored stamp is ISO-8601, or SQLite's "YYYY-MM-DD HH:MM:SS" (UTC).
  function stampMs(value) {
    if (!value) return NaN;
    let text = String(value).replace(" ", "T");
    if (!/[zZ]|[+-]\d\d:?\d\d$/.test(text)) text += "Z";
    return Date.parse(text);
  }
  // The done tasks History renders as a ``.history-item``: state "done"
  // with a parseable ``completed_at``. Shared by the History lens and
  // the Graph caption so the caption's count can never drift from what
  // History actually renders (an undated done task is still done, but
  // is not one of these -- History says so in prose, not as an item).
  function historyDated(list) {
    return list.filter((t) => isDone(t) && !isNaN(stampMs(t.completed_at)));
  }

  // What the graph lens draws: ``items`` ({id, task} or {id, chip}), each
  // item's drawn prerequisites (``deps``), and the Ready pool (null when
  // the whole graph is shown).
  function graphModel(p, all) {
    // INFRA-609: cancelled work leaves the graph in every mode -- never a
    // node, never an edge (a live task never waits on a cancelled one
    // here; a legacy link the backend could not move is reported in the
    // Cancelled section instead).
    const list = all.filter((t) => !isCancelled(t));
    const ids = new Set(list.map((t) => t.task_id));
    const within = (t) => prereqs(t).filter((d) => ids.has(d.task_id)).map((d) => d.task_id);
    if (focusId && getTask(focusId) && !isCancelled(getTask(focusId))) {
      // Focus mode: the focused task and its neighbours two steps out,
      // either direction, whatever their state.
      const dependents = {};
      list.forEach((t) => within(t).forEach((d) => { (dependents[d] = dependents[d] || []).push(t.task_id); }));
      const keep = new Set([focusId]);
      let ring = [focusId];
      for (let step = 0; step < 2; step += 1) {
        const next = [];
        ring.forEach((id) => {
          const t = getTask(id);
          (t ? within(t) : []).concat(dependents[id] || []).forEach((n) => { if (!keep.has(n)) { keep.add(n); next.push(n); } });
        });
        ring = next;
      }
      const shown = list.filter((t) => keep.has(t.task_id));
      if (!shown.some((t) => t.task_id === focusId)) shown.unshift(getTask(focusId));
      const deps = new Map(shown.map((t) => [t.task_id, within(t).filter((d) => keep.has(d))]));
      return { items: shown.map((t) => ({ id: t.task_id, task: t })), deps, pool: null };
    }
    if (!atScale(p)) {
      return { items: list.map((t) => ({ id: t.task_id, task: t })), deps: new Map(list.map((t) => [t.task_id, within(t)])), pool: null };
    }
    // The pool is this PROJECT's own not-started work -- a related
    // project's not-started prerequisite (relatedTasks pulls those in as
    // graph context) never leaks into "Dispatch picks from here".
    const ownIds = new Set((p.tasks || []).map((t) => t.task_id));
    const pool = list.filter((t) => inPool(t) && ownIds.has(t.task_id)).sort(byPriority);
    const frontier = list.filter((t) => !finished(t) && !inPool(t));
    const front = new Set(frontier.map((t) => t.task_id));
    const items = frontier.map((t) => ({ id: t.task_id, task: t }));
    const deps = new Map(frontier.map((t) => [t.task_id, prereqs(t).filter((d) => front.has(d.task_id)).map((d) => d.task_id)]));


    // One "✓ N done" chip per cluster: a connected group of frontier work.
    const root = {};
    const find = (id) => { while (root[id] !== id) { root[id] = root[root[id]]; id = root[id]; } return id; };
    frontier.forEach((t) => { root[t.task_id] = t.task_id; });
    frontier.forEach((t) => prereqs(t).forEach((d) => { if (front.has(d.task_id)) root[find(d.task_id)] = find(t.task_id); }));
    const clusters = {};
    frontier.forEach((t) => { (clusters[find(t.task_id)] = clusters[find(t.task_id)] || []).push(t); });
    const clusterKey = (members) => members.map((t) => t.task_id).sort()[0];
    // A done prerequisite shared by two clusters is counted ONCE, in the
    // first cluster (by its own key, so the assignment is stable across
    // renders) that needs it -- never double-counted across two chips.
    const chipOf = new Map();
    Object.values(clusters).sort((a, b) => {
      const ka = clusterKey(a), kb = clusterKey(b);
      return ka < kb ? -1 : ka > kb ? 1 : 0;
    }).forEach((members) => {
      const key = clusterKey(members);
      members.forEach((t) => prereqs(t).forEach((d) => {
        if (isDone(d) && !chipOf.has(d.task_id)) chipOf.set(d.task_id, key);
      }));
    });
    const doneByChip = {};
    chipOf.forEach((key, taskId) => { (doneByChip[key] = doneByChip[key] || []).push(getTask(taskId)); });
    // Prune expanded chip keys the current model no longer has: a stale
    // key (from a search, filter or snapshot that reshaped the clusters)
    // never renders an unlabeled "Collapse done" control.
    [...expandedDone].forEach((key) => { if (!doneByChip[key]) expandedDone.delete(key); });
    const added = new Set();
    Object.keys(doneByChip).forEach((key) => {
      const done = doneByChip[key];
      if (expandedDone.has(key)) {
        done.forEach((d) => { if (!added.has(d.task_id)) { added.add(d.task_id); items.unshift({ id: d.task_id, task: d }); deps.set(d.task_id, []); } });
        return;
      }
      const chip = "done:" + key;
      items.unshift({ id: chip, chip: { key, count: done.length, expanded: false } });
      deps.set(chip, []);
    });
    frontier.forEach((t) => prereqs(t).forEach((d) => {
      if (!isDone(d)) return;
      const key = chipOf.get(d.task_id);
      const target = expandedDone.has(key) ? d.task_id : "done:" + key;
      if (deps.get(t.task_id).indexOf(target) === -1) deps.get(t.task_id).push(target);
    }));
    return { items, deps, pool, hidden: historyDated(list.filter((t) => ownIds.has(t.task_id))).length };
  }

  // The project's own tasks plus any prerequisite owned by another project.
  function relatedTasks(p) {
    if (!p) return [];
    const ids = new Set();
    const out = [];
    function include(t) {
      if (!t || ids.has(t.task_id)) return;
      ids.add(t.task_id);
      out.push(t);
    }
    (p.tasks || []).forEach(include);
    (p.tasks || []).forEach((t) => prereqs(t).forEach(include));
    return out.filter(matches);
  }

  // ---- shell --------------------------------------------------------------
  function notify(message) {
    const toast = $("#toast");
    toast.textContent = message;
    toast.classList.add("show");
    clearTimeout(window.__toastTimer);
    window.__toastTimer = setTimeout(() => toast.classList.remove("show"), 3300);
  }

  function nav() {
    // INFRA-615: each project is its name (ellipsis, full name in the
    // title) plus an archive action that opens the same confirmation as
    // the Projects page.
    $("#projectNav").innerHTML = projects().map((p) => '<div class="project-nav-item">' +
      '<button class="navbutton project-nav ' + (p.project_key === projectKey && view === "work" ? "active" : "") +
      '" data-project="' + esc(p.project_key) + '" title="' + esc(p.project_key) + '"><span class="project-nav-name">' +
      esc(p.project_key) + "</span></button>" +
      '<button class="ghost small project-nav-archive" data-project-archive="' + esc(p.project_key) +
      '" aria-label="Archive ' + esc(p.project_key) + '" title="Archive ' + esc(p.project_key) + '">×</button></div>').join("") ||
      '<span class="muted empty-inline">' + (snapshot ? "No projects" : snapshotError ? "Unavailable" : "Loading…") + "</span>";
    const p = currentProject();
    $("#crumb").textContent = view === "work" ? (p ? p.project_key : "Work") : view[0].toUpperCase() + view.slice(1);
    document.querySelectorAll(".sidebar-foot .navbutton").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  }

  function head(actions) { return '<div class="pagehead"><div class="actions">' + (actions || "") + "</div></div>"; }

  function liveStatus() {
    const parts = [];
    if (offline) parts.push("Offline; showing the last snapshot. Edits are not saved until Harness answers.");
    else if (snapshotError && snapshot) parts.push("Live refresh unavailable (" + snapshotError + "); showing the last snapshot.");
    if (snapshot && snapshot.stale) parts.push("The projection is behind; facts may be stale.");
    if (snapshot && (snapshot.unavailable || []).length) parts.push("Unavailable: " + snapshot.unavailable.join(", ") + ".");
    if (snapshot && snapshot.truncated) parts.push("Showing a truncated snapshot.");
    const text = parts.join(" ");
    const node = $("#liveStatus");
    if (node.textContent !== text) node.textContent = text;
  }

  function canRerender() {
    const active = document.activeElement;
    if (active && $("#page").contains(active) && active.matches("input,textarea,select,[contenteditable]")) return false;
    if (document.querySelector("#page details.more-menu[open]")) return false;
    return true;
  }

  // A re-render replaces #page's markup, so the focused control is found
  // again by what it is (its data-task/data-action/... attribute and its
  // position among its twins) and gets its focus, value and selection
  // back.
  const FOCUS_KEYS = ["task", "action", "field", "lens", "view", "project", "section", "filter", "focus", "doneCluster"];
  function focusMark() {
    const page = $("#page");
    const active = document.activeElement;
    if (!active || active === page || !page.contains(active)) return null;
    const key = FOCUS_KEYS.find((k) => active.dataset && active.dataset[k] !== undefined);
    let selector = "";
    if (key) selector = active.tagName.toLowerCase() + "[data-" + key + '="' + CSS.escape(active.dataset[key]) + '"]';
    else if (active.matches("summary") && active.parentElement && active.parentElement.dataset.section) {
      selector = 'details[data-section="' + CSS.escape(active.parentElement.dataset.section) + '"] > summary';
    } else return null;
    const mark = { selector, index: Array.prototype.indexOf.call(page.querySelectorAll(selector), active) };
    if (typeof active.value === "string") {
      mark.value = active.value;
      try {
        mark.start = active.selectionStart;
        mark.end = active.selectionEnd;
        mark.direction = active.selectionDirection;
      } catch (error) { /* no selection on this control type */ }
    }
    return mark;
  }
  function restoreFocus(mark) {
    if (!mark) return;
    const list = $("#page").querySelectorAll(mark.selector);
    const node = list[mark.index] || list[0];
    if (!node || node === document.activeElement) return;
    if (mark.value !== undefined && typeof node.value === "string" && node.value !== mark.value) node.value = mark.value;
    node.focus({ preventScroll: true });
    if (typeof mark.start === "number" && node.setSelectionRange) {
      try { node.setSelectionRange(mark.start, mark.end, mark.direction || "none"); } catch (error) { /* no selection */ }
    }
  }

  function render() {
    const mark = focusMark();
    stopGraphAnimation();
    graphResizeObserver.disconnect();
    pendingRender = false;
    byId = index();
    if (!projectKey || !getProject(projectKey)) projectKey = projects()[0] ? projects()[0].project_key : "";
    if (projectKey !== scopedProject) {
      scopedProject = projectKey;
      filters.state = filters.priority = filters.milestone = "";
      expandedDone.clear();
    }
    nav();
    liveStatus();
    const p = currentProject();
    if (view === "work") renderWork(p);
    else if (view === "projects") renderProjects();
    else if (view === "workers") renderWorkers(p);
    else if (view === "delivery") renderDelivery(p);
    else renderSettings();
    restoreFocus(mark);
  }

  function requestRender() {
    if (canRerender()) render();
    else pendingRender = true;
  }

  // ---- Work ---------------------------------------------------------------
  function boardFor(p) {
    if (!p) return null;
    return load(facts.board, p.project_key, "/dashboard/api/board?project=" + encodeURIComponent(p.project_key), () => {
      if (view === "work" || view === "delivery" || view === "workers") requestRender();
    });
  }

  function attentionTasks(p) { return relatedTasks(p).filter((t) => stateOf(t)[0] === "attention"); }

  function renderWork(p) {
    if (!snapshot) {
      $("#page").innerHTML = '<div class="empty">' + (snapshotError ? "Work graph " + unavailable(snapshotError) : "Loading…") + "</div>";
      return;
    }
    if (!p) {
      $("#page").innerHTML = '<div class="empty">No projects. <jo-button variant="outline" size="sm" data-action="add-project">+ Project</jo-button></div>';
      return;
    }
    const board = boardFor(p);
    const own = p.tasks || [];
    const count = (fn) => own.filter(fn).length;
    const building = count((t) => stateOf(t)[0] === "working");
    const reviewing = count((t) => stateOf(t)[0] === "review");
    const waiting = count((t) => stateOf(t)[0] === "waiting");
    // Cancelled work is not done work: neither side of "done/total"
    // counts it.
    const done = count((t) => t.state === "done");
    const total = count((t) => t.state !== "cancelled");
    const attention = attentionTasks(p).length;
    const decisions = board && board.data && board.data.board ? (board.data.board.decisions || []).length : 0;
    const paused = board && board.data && board.data.board && (board.data.board.fences || []).some((f) => f.kind === "project_pause");
    const attentionText = attention + decisions;
    const workers = p.worker_limit !== undefined && p.worker_limit !== null
      ? ' <b>·</b> <span class="muted" title="Observed occupancy: ' + esc(p.worker_count) + "; configured capacity: " + esc(p.worker_limit) + '">' +
        esc(p.worker_count) + "/" + esc(p.worker_limit) + " workers</span>" : "";
    $("#page").innerHTML =
      '<div class="project-pulse" aria-label="Project progress"><span>' +
      (paused ? "Paused" : building + " building <b>·</b> " + reviewing + " reviewing <b>·</b> " + waiting + " waiting") +
      " <b>·</b> " + done + "/" + total + " done" + workers + "</span>" +
      (attentionText ? '<button class="attention-link" data-action="show-attention">' + attentionText + " need" + (attentionText === 1 ? "s" : "") + " attention ↗</button>" : "") +
      (board && board.error ? '<span class="muted">Board ' + unavailable(board.error) + "</span>" : "") +
      "</div>" +
      '<div class="work-toolbar"><div class="tabs" aria-label="Work view">' +
      [["graph", "Graph"], ["history", "History"], ["outline", "List"]].map(([l, name]) => '<button class="' + (lens === l ? "selected" : "") + '" data-lens="' + l + '">' + name + "</button>").join("") +
      "</div>" + filtersHTML(p) + '<div class="actions"><jo-button variant="outline" size="sm" data-action="add-task">+ Task</jo-button>' +
      '<details class="more-menu"><summary aria-label="Project actions" title="Project actions">···</summary><div>' +
      '<button data-action="edit-project">Project settings</button><button data-view="workers">Workers</button><button data-view="delivery">Delivery</button>' +
      "</div></details></div></div>" +
      '<div id="taskCreate" class="task-create-holder"></div>' +
      (p.graph_wait_reason ? '<p class="notice">' + esc(p.graph_wait_reason) + "</p>" : "") +
      '<section class="workspace"><div class="work-area"><div id="workCanvas"></div></div></section>' +
      (lens === "graph" ? '<div class="graph-controls" aria-label="Graph controls"><button data-action="zoom-out" aria-label="Zoom out">−</button><button data-action="fit">Fit</button><button data-action="zoom-in" aria-label="Zoom in">+</button>' +
        '<details class="color-key"><summary>Key</summary><div><span class="state-planned">Ready</span><span class="state-working">Building</span><span class="state-review">In review</span><span class="state-waiting">Waiting</span><span class="state-done">Done</span><span class="state-attention">Needs attention</span></div></details></div>' : "") +
      cancelledHTML(p);
    renderCanvas();
  }

  // ---- INFRA-609: the Cancelled section -----------------------------------
  // Cancelled work is never in the graph. It is listed here, collapsed by
  // default: what it was, when and why it was cancelled, and where its
  // links went.
  function cancelledOn(value) {
    const ms = stampMs(value);
    return isNaN(ms) ? "" : new Date(ms).toISOString().slice(0, 10);
  }
  // [label, text before the replacement, text after it]; the replacement
  // (a focus link when it is live work) sits between the two, or the
  // whole line is the first text when there is none. While live tasks
  // still depend on it (liveDependents > 0) its links were NOT moved or
  // removed, so the line says only what it was; the warning says the rest.
  function cancelledReason(c, hasReplacement, liveDependents) {
    const reason = c && c.reason;
    const held = liveDependents > 0;
    if ((reason === "duplicate" || reason === "superseded") && hasReplacement) {
      return [reason === "duplicate" ? "Duplicate" : "Superseded",
        reason === "duplicate" ? "A duplicate of " : "Replaced by ", held ? "." : "; its links moved there."];
    }
    const removed = held ? "." : "; its links were removed.";
    if (reason === "duplicate") return ["Duplicate", "A duplicate with no replacement recorded" + removed, ""];
    if (reason === "superseded") return ["Superseded", "Superseded with no replacement recorded" + removed, ""];
    if (reason === "obsolete") return ["Obsolete", "No longer needed" + removed, ""];
    return ["Cancelled", "Cancelled with no reason recorded.", ""];
  }
  function cancelledItemHTML(t, liveDependents) {
    const c = t.cancellation || {};
    const target = c.replaced_by ? getTask(c.replaced_by) : null;
    const replacementName = target ? taskLabel(target) : c.replaced_by || "";
    const [label, before, after] = cancelledReason(c, Boolean(replacementName), liveDependents || 0);
    const linked = (c.reason === "duplicate" || c.reason === "superseded") && replacementName;
    const replacement = !linked ? ""
      : target && !isCancelled(target)
        ? '<button class="text-button cancelled-replacement" data-focus="' + esc(target.task_id) + '" data-replacement="' + esc(target.task_id) + '">' + esc(replacementName) + "</button>"
        : '<span class="cancelled-replacement">' + esc(replacementName) + "</span>";
    const id = t.issue_id || t.task_id;
    const idHTML = t.linear_url
      ? '<a class="cancelled-id" href="' + esc(t.linear_url) + '" target="_blank" rel="noopener noreferrer">' + esc(id) + "</a>"
      : '<span class="cancelled-id">' + esc(id) + "</span>";
    const date = cancelledOn(c.cancelled_at);
    const meta = [label + (c.reason && c.reason_recorded === false ? " (inferred from its note)" : ""), date ? "cancelled " + date : ""].filter(Boolean);
    return '<li class="cancelled-item" data-cancelled-task="' + esc(t.task_id) + '">' +
      '<div class="cancelled-head"><span class="cancelled-title">' + esc(taskLabel(t)) + "</span>" + idHTML + "</div>" +
      '<p class="cancelled-line">' + esc(before) + replacement + esc(after) + "</p>" +
      '<p class="cancelled-meta">' + esc(meta.join(" · ")) + "</p>" +
      (c.note ? '<p class="cancelled-note">' + esc(c.note) + "</p>" : "") +
      (liveDependents ? '<p class="cancelled-warning">Still linked as a prerequisite of ' + liveDependents + " live task" + (liveDependents === 1 ? "" : "s") +
        '. <code>harness work-graph reconcile</code> moves the link or prints the command that fixes it.</p>' : "") +
      "</li>";
  }
  function cancelledHTML(p) {
    const own = p.tasks || [];
    const cancelled = own.filter(isCancelled).sort((a, b) => {
      const ma = stampMs(a.cancellation && a.cancellation.cancelled_at), mb = stampMs(b.cancellation && b.cancellation.cancelled_at);
      return (isNaN(mb) ? 0 : mb) - (isNaN(ma) ? 0 : ma) || byPriority(a, b);
    });
    if (!cancelled.length) return "";
    const dependents = {};
    own.forEach((t) => {
      if (finished(t)) return;
      prereqs(t).forEach((d) => { if (isCancelled(d)) dependents[d.task_id] = (dependents[d.task_id] || 0) + 1; });
    });
    return '<details class="cancelled-section" data-section="cancelled"' + (openSections.has("cancelled") ? " open" : "") +
      "><summary>Cancelled (" + cancelled.length + ")</summary>" +
      '<ul class="cancelled-list">' + cancelled.map((t) => cancelledItemHTML(t, dependents[t.task_id] || 0)).join("") + "</ul></details>";
  }

  function filtersHTML(p) {
    const option = (key, value, label) => '<option value="' + esc(value) + '"' + (filters[key] === value ? " selected" : "") + ">" + esc(label) + "</option>";
    const priorities = [...new Set((p.tasks || []).map((t) => t.priority).filter((v) => v !== null && v !== undefined))].sort((a, b) => a - b);
    return '<div class="work-filters" aria-label="Filters">' +
      '<select data-filter="state" aria-label="Filter by state">' + option("state", "", "All states") +
      [["planned", "Ready"], ["working", "Building"], ["review", "In review"], ["waiting", "Waiting"], ["attention", "Needs attention"], ["done", "Done"]]
        .map(([v, l]) => option("state", v, l)).join("") + "</select>" +
      '<select data-filter="priority" aria-label="Filter by priority">' + option("priority", "", "All priorities") +
      priorities.map((v) => option("priority", String(v), "P" + v)).join("") + "</select>" +
      ((p.milestones || []).length ? '<select data-filter="milestone" aria-label="Filter by milestone">' + option("milestone", "", "All milestones") +
        p.milestones.map((m) => option("milestone", m, m)).join("") + "</select>" : "") +
      "</div>";
  }

  function renderCanvas() {
    const p = currentProject();
    if (!p || !$("#workCanvas")) return;
    const list = relatedTasks(p);
    if (lens === "graph") renderGraph(p, list);
    else if (lens === "history") renderHistory(p, list);
    else renderOutline(p, list);
    mountEditor(p);
  }

  // Longest-path layering by prerequisites, then a barycentre pass per
  // layer so a task sits near the tasks it waits on.
  function layers(items, deps) {
    const list = items.map((item) => item.id);
    const ids = new Set(list);
    const drawn = (id) => (deps.get(id) || []).filter((d) => ids.has(d));
    const layer = {};
    function depth(id, seen) {
      if (layer[id] !== undefined) return layer[id];
      if (seen.has(id)) return 0;
      seen.add(id);
      let max = -1;
      drawn(id).forEach((d) => { max = Math.max(max, depth(d, seen)); });
      seen.delete(id);
      layer[id] = max + 1;
      return max + 1;
    }
    list.forEach((id) => depth(id, new Set()));
    const order = {};
    list.forEach((id, i) => { order[id] = i; });
    const maxLayer = Math.max(0, ...list.map((id) => layer[id]));
    for (let pass = 0; pass < 2; pass += 1) {
      for (let l = 0; l <= maxLayer; l += 1) {
        const row = list.filter((id) => layer[id] === l);
        const centre = (id) => {
          const ds = drawn(id);
          return ds.length ? ds.reduce((s, d) => s + order[d], 0) / ds.length : order[id];
        };
        row.sort((a, b) => centre(a) - centre(b) || order[a] - order[b]);
        row.forEach((id, i) => { order[id] = i; });
      }
    }
    return { layer, order, maxLayer };
  }

  let graphAnimation = null;
  let graphGeometry = new Map();
  let graphTarget = "";
  let graphProject = "";
  let graphAnimationWorld = null;
  // A superseded tween never reaches onComplete: clear its settle flag here,
  // or a layout that then paints directly would leave it set forever.
  function stopGraphAnimation() {
    if (graphAnimation) graphAnimation.pause();
    graphAnimation = null;
    window.__dagAnimating = false;
  }
  const reducedGraphMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const graphResizeObserver = new ResizeObserver(() => { if ($(".graph-world")) layoutGraph(); });
  let graphDeps = new Map();

  function poolHTML(pool) {
    return '<aside class="ready-pool" aria-label="Ready pool"><h3>Ready pool <span class="muted">' + pool.length + "</span></h3>" +
      '<p class="muted">Not started, nothing unfinished ahead. Dispatch picks from here.</p>' +
      (pool.length ? "<ol>" + pool.map((t) => {
        const [cls, label] = stateOf(t);
        return '<li><button class="pool-item state-' + cls + '" data-focus="' + esc(t.task_id) + '" data-pool-task="' + esc(t.task_id) +
          '" title="' + esc(label) + '" aria-label="' + esc(taskLabel(t)) + ", " + esc(label) + ', show in graph"><span>' + esc(taskLabel(t)) + "</span>" +
          '<span class="pool-meta">' + esc(t.priority === null || t.priority === undefined ? "–" : "P" + t.priority) + "</span></button></li>";
      }).join("") + "</ol>" : '<p class="empty-inline">' + (query ? "No ready tasks match." : "No ready tasks.") + "</p>") +
      "</aside>";
  }

  function graphCaption(p, model) {
    if (focusId && getTask(focusId) && !isCancelled(getTask(focusId))) {
      return '<p class="graph-scope">Focused on ' + esc(taskLabel(getTask(focusId))) + " and its neighbours two steps out " +
        '<button class="text-button" data-action="clear-focus">Clear focus</button></p>';
    }
    if (model.pool) {
      const shown = model.items.filter((item) => item.task && !finished(item.task)).length;
      return '<p class="graph-scope">Frontier: ' + shown + " unfinished · " + model.pool.length + " ready in the pool · " +
        model.hidden +
        ' finished in <button class="text-button" data-lens="history">History</button> ' +
        // Expanded done prerequisites fold back into their cluster's chip.
        [...expandedDone].map((k) => '<button class="text-button" data-done-cluster="' + esc(k) + '">Collapse done</button> ').join("") +
        '<button class="text-button" data-action="graph-all">Show all ' + (p.tasks || []).length + "</button></p>";
    }
    if ((p.tasks || []).length > FRONTIER_MIN_TASKS) {
      return '<p class="graph-scope">All ' + (p.tasks || []).length + ' tasks <button class="text-button" data-action="graph-frontier">Show frontier</button></p>';
    }
    return "";
  }

  function renderGraph(p, list) {
    stopGraphAnimation();
    graphResizeObserver.disconnect();
    if (!$(".graph-frame") || graphProject !== p.project_key) { graphGeometry = new Map(); graphTarget = ""; }
    graphProject = p.project_key;
    const canvas = $("#workCanvas");
    const oldFrame = $(".graph-frame");
    const scrollTop = oldFrame ? oldFrame.scrollTop : 0;
    const scrollLeft = oldFrame ? oldFrame.scrollLeft : 0;
    const filtered = query || filters.state || filters.priority || filters.milestone;
    if (!list.length) {
      canvas.innerHTML = '<div class="empty">' + (filtered ? "No tasks match the search." : 'No tasks. <jo-button variant="outline" size="sm" data-action="add-task">+ Task</jo-button>') + "</div>";
      return;
    }
    const model = graphModel(p, list);
    graphDeps = model.deps;
    const items = model.items;
    const caption = graphCaption(p, model);
    const pool = model.pool ? poolHTML(model.pool) : "";
    const withPool = (frame) => caption + (model.pool ? '<div class="scale-layout">' + pool + '<div class="scale-graph">' + frame + "</div></div>" : frame);
    if (!items.length) {
      canvas.innerHTML = withPool('<div class="empty">No unfinished work outside the Ready pool.</div>');
      return;
    }
    canvas.innerHTML = withPool('<div class="graph-frame"></div>');
    const narrow = model.pool ? $(".graph-frame").clientWidth < 740 : canvas.clientWidth < 1000;
    const { layer, order, maxLayer } = layers(items, model.deps);
    const perLayer = {};
    items.forEach((item) => { perLayer[layer[item.id]] = Math.max(perLayer[layer[item.id]] || 0, order[item.id] + 1); });
    const widest = Math.max(1, ...Object.values(perLayer));
    const width = narrow ? Math.max(620, 40 + widest * 200) : Math.max(model.pool ? 800 : 1080, 60 + (maxLayer + 1) * 270);
    const base = (item) => narrow
      ? [20 + order[item.id] * 200, 30 + layer[item.id] * 135]
      : [30 + layer[item.id] * 270, 40 + order[item.id] * 100];
    const frameHTML = '<div class="graph-frame" tabindex="0" aria-label="Task graph"><div class="graph-sizer"><div class="graph-world" data-width="' + width + '" data-narrow="' + narrow + '">' +
      '<svg class="graph-connections" width="' + width + '" aria-hidden="true"></svg>' +
      items.map((item) => {
        const [x, y] = base(item);
        if (item.chip) {
          return '<article class="graph-chip state-done" data-node-id="' + esc(item.id) + '" data-chip="' + esc(item.chip.key) + '" data-base-x="' + x + '" data-base-y="' + y + '">' +
            '<button class="node done-chip" data-done-cluster="' + esc(item.chip.key) + '" aria-expanded="false" aria-label="' + item.chip.count +
            ' done prerequisites, show them">✓ ' + item.chip.count + " done</button></article>";
        }
        const t = item.task;
        const open = t.task_id === selected;
        const [cls, label] = stateOf(t);
        const owner = projectOf(t.task_id);
        const shared = owner && owner.project_key !== p.project_key;
        return '<article class="graph-node state-' + cls + " " + (open ? "expanded" : "") + " " + (shared ? "shared-task" : "") +
          '" data-node-id="' + esc(t.task_id) + '" data-task-id="' + esc(t.task_id) + '" data-state="' + displayState(t) +
          '" data-base-x="' + x + '" data-base-y="' + y + '">' +
          (open
            ? '<div class="expanded-heading"><span class="editable-line">' + esc(taskLabel(t)) + "</span>" +
              (focusId === t.task_id ? "" : '<button class="focus-node" data-focus="' + esc(t.task_id) + '" aria-label="Focus on ' + esc(taskLabel(t)) + '">Focus</button>') +
              '<button class="node-toggle collapse-node" data-task="' + esc(t.task_id) + '" aria-label="Collapse ' + esc(taskLabel(t)) + '" aria-expanded="true">−</button></div>' +
              '<div id="task-expanded-content" role="region" aria-label="' + esc(taskLabel(t)) + ' details">' + taskDetails(t) + "</div>"
            : '<button class="node-toggle node" data-task="' + esc(t.task_id) + '" title="' + esc(label) + '" aria-expanded="false" aria-label="' + esc(taskLabel(t)) + ", " + esc(label) + '"><span class="node-copy"><span>' + esc(taskLabel(t)) + "</span>" +
              (shared ? '<span class="shared-origin">' + esc(owner.project_key) + "</span>" : "") + "</span></button>") +
          "</article>";
      }).join("") + "</div></div></div>";
    canvas.innerHTML = withPool(frameHTML);
    const world = $(".graph-world");
    world.style.width = width + "px";
    world.querySelectorAll(".graph-node").forEach((n) => { n.style.left = n.dataset.baseX + "px"; n.style.top = n.dataset.baseY + "px"; });
    layoutGraph();
    const frame = $(".graph-frame");
    frame.scrollLeft = scrollLeft;
    frame.scrollTop = scrollTop;
    document.querySelectorAll(".expanded-heading,#task-expanded-content").forEach((n) => graphResizeObserver.observe(n));
  }

  function layoutGraph() {
    const world = $(".graph-world");
    if (!world) return;
    const nodes = [...world.querySelectorAll(".graph-node,.graph-chip")];
    const expanded = nodes.find((n) => n.dataset.nodeId === selected);
    const narrow = world.dataset.narrow === "true";
    const width = Number(world.dataset.width);
    nodes.forEach((n) => { n.style.width = ""; n.style.height = ""; });
    const extra = expanded ? Math.max(0, expanded.offsetHeight - 68) : 0;
    const selectedY = expanded ? Number(expanded.dataset.baseY) : Infinity;
    const target = new Map(nodes.map((n) => {
      let x = Number(n.dataset.baseX), y = Number(n.dataset.baseY);
      if (n === expanded) x = Math.max(12, Math.min(width - 312, x - 60));
      if (y > selectedY) y += extra;
      return [n.dataset.nodeId, { x, y, w: n.offsetWidth, h: n.offsetHeight }];
    }));
    const signature = JSON.stringify([...target]);
    const same = graphTarget === signature && graphAnimationWorld === world;
    graphTarget = signature;
    graphAnimationWorld = world;
    const from = new Map([...target].map(([id, to]) => [id, graphGeometry.get(id) || to]));
    const height = Math.max(narrow ? 735 : 650, ...[...target.values()].map((r) => r.y + r.h + 90));
    const paint = (progress) => {
      if (!world.isConnected) return;
      nodes.forEach((n) => {
        const id = n.dataset.nodeId, a = from.get(id), b = target.get(id), r = {};
        ["x", "y", "w", "h"].forEach((k) => { r[k] = a[k] + (b[k] - a[k]) * progress; });
        graphGeometry.set(id, r);
        n.style.left = r.x + "px"; n.style.top = r.y + "px"; n.style.width = r.w + "px"; n.style.height = r.h + "px";
      });
      const visibleHeight = Math.max(height, ...[...graphGeometry.values()].map((r) => r.y + r.h + 90));
      world.style.height = visibleHeight + "px";
      world.dataset.height = visibleHeight;
      world.querySelector("svg").setAttribute("height", visibleHeight);
      drawGraphConnections(world, nodes, narrow, width);
      applyZoom();
    };
    if (same) { paint(0); return; }
    stopGraphAnimation();
    const changed = [...target].some(([id, r]) => { const a = from.get(id); return ["x", "y", "w", "h"].some((k) => Math.abs(r[k] - a[k]) > 0.5); });
    if (!changed || reducedGraphMotion.matches || !window.anime) { paint(1); world.dataset.moving = "false"; return; }
    paint(0);
    world.dataset.moving = "true";
    window.__dagAnimating = true;
    const frame = { progress: 0 };
    graphAnimation = window.anime.animate(frame, {
      progress: 1, duration: 320, ease: "outCubic",
      onUpdate: () => paint(frame.progress),
      onComplete: () => { paint(1); world.dataset.moving = "false"; window.__dagAnimating = false; },
    });
  }

  function drawGraphConnections(world, nodes, narrow, width) {
    const svg = world.querySelector("svg");
    const byNode = new Map(nodes.map((n) => [n.dataset.nodeId, n]));
    let paths = "";
    nodes.forEach((n) => {
      const t = getTask(n.dataset.nodeId);
      if (!t) return;
      (graphDeps.get(n.dataset.nodeId) || []).forEach((fromId) => {
        const f = byNode.get(fromId);
        if (!f) return;
        const d = getTask(fromId);
        const fx = f.offsetLeft, fy = f.offsetTop, fw = f.offsetWidth, fh = f.offsetHeight;
        const tx = n.offsetLeft, ty = n.offsetTop, tw = n.offsetWidth;
        let path;
        if (narrow) {
          path = "M" + (fx + fw / 2) + " " + (fy + fh) + " C" + (fx + fw / 2) + " " + (fy + fh + 35) + "," + (tx + tw / 2) + " " + (ty - 35) + "," + (tx + tw / 2) + " " + ty;
        } else {
          const x1 = fx + fw, y1 = fy + 34, x2 = tx, y2 = ty + 34;
          path = "M" + x1 + " " + y1 + " C" + (x1 + 35) + " " + y1 + "," + (x2 - 35) + " " + y2 + "," + x2 + " " + y2;
        }
        paths += '<path class="graph-edge ' + (!d || displayState(d) === "done" ? "finished" : "") + " " +
          (t.task_id === selected || fromId === selected ? "related-edge" : "") +
          '" data-from="' + esc(fromId) + '" data-to="' + esc(t.task_id) + '" d="' + path + '"/>';
      });
    });
    svg.innerHTML = paths;
    void width;
  }

  function fitGraph() {
    const w = $(".graph-world"), f = $(".graph-frame");
    if (!w || !f) return;
    zoom = Math.min(1, (f.clientWidth - 32) / Number(w.dataset.width), (f.clientHeight - 24) / Number(w.dataset.height));
    zoom = Math.max(0.4, zoom);
    applyZoom();
  }

  function applyZoom() {
    const w = $(".graph-world"), z = $(".graph-sizer");
    if (!w || !z) return;
    w.style.transform = "scale(" + zoom + ")";
    z.style.width = Number(w.dataset.width) * zoom + "px";
    z.style.height = Number(w.dataset.height) * zoom + "px";
  }

  function renderOutline(p, list) {
    $("#workCanvas").innerHTML = '<div class="table-wrap"><table><thead><tr><th>Task</th><th>Owner</th></tr></thead><tbody>' +
      (list.length ? list.map((t) => {
        const [cls, label] = stateOf(t);
        return '<tr class="outline-row state-' + cls + " " + (selected === t.task_id ? "selected" : "") + '" data-task-id="' + esc(t.task_id) + '" data-state="' + displayState(t) + '" title="' + esc(label) + '">' +
          '<td><button class="text-button node-toggle" data-task="' + esc(t.task_id) + '" aria-label="' + esc(taskLabel(t)) + ", " + esc(label) + '" aria-expanded="' + (selected === t.task_id) + '">' + esc(taskLabel(t)) + "</button>" +
          '<span class="subline">' + esc(t.issue_id || "Local task") + "</span></td><td>" + esc(t.owner_role || "") + "</td></tr>" +
          (selected === t.task_id ? '<tr><td colspan="2"><div class="inline-row-details state-' + cls + '" data-task-id="' + esc(t.task_id) + '">' +
            '<span class="editable-line">' + esc(taskLabel(t)) + "</span>" + taskDetails(t) + "</div></td></tr>" : "");
      }).join("") : '<tr><td colspan="2" class="empty-inline">' + (query ? "No tasks match the search." : "No tasks.") + "</td></tr>") +
      "</tbody></table></div>";
  }

  // INFRA-565: finished work by when it completed -- one column per UTC
  // day, in completion order within the day, with faint dependency edges
  // between finished tasks. Selecting one focuses it in the graph.
  const HISTORY_COLUMN = 250, HISTORY_ITEM = 220, HISTORY_ROW = 52, HISTORY_TOP = 34;
  function renderHistory(p, list) {
    // This project's OWN done work -- a related project's finished
    // prerequisite (relatedTasks pulls those in as graph context) never
    // leaks into another project's History.
    const ownIds = new Set((p.tasks || []).map((t) => t.task_id));
    const own = list.filter((t) => ownIds.has(t.task_id));
    const done = own.filter(isDone);
    const dated = historyDated(own)
      .sort((a, b) => stampMs(a.completed_at) - stampMs(b.completed_at) || (a.task_id < b.task_id ? -1 : 1));
    const undated = done.length - dated.length;
    const days = [];
    const place = {};
    dated.forEach((t) => {
      const day = new Date(stampMs(t.completed_at)).toISOString().slice(0, 10);
      if (!days.length || days[days.length - 1].day !== day) days.push({ day, tasks: [] });
      const column = days[days.length - 1];
      place[t.task_id] = [20 + (days.length - 1) * HISTORY_COLUMN, HISTORY_TOP + column.tasks.length * HISTORY_ROW];
      column.tasks.push(t);
    });
    const note = '<p class="graph-scope">' + dated.length + " finished, in completion order" +
      (undated ? " · " + undated + " finished with no recorded completion time" : "") + "</p>";
    if (!dated.length) {
      $("#workCanvas").innerHTML = note + '<div class="empty">' + (done.length ? "No completion times recorded." : "Nothing finished yet.") + "</div>";
      return;
    }
    const width = 40 + days.length * HISTORY_COLUMN;
    const height = HISTORY_TOP + 20 + Math.max(...days.map((d) => d.tasks.length)) * HISTORY_ROW;
    let edges = "";
    dated.forEach((t) => prereqs(t).forEach((d) => {
      const from = place[d.task_id], to = place[t.task_id];
      if (!from) return;
      const x1 = from[0] + HISTORY_ITEM, y1 = from[1] + 20, x2 = to[0], y2 = to[1] + 20;
      edges += '<path class="history-edge" data-from="' + esc(d.task_id) + '" data-to="' + esc(t.task_id) + '" d="M' + x1 + " " + y1 +
        " C" + (x1 + 20) + " " + y1 + "," + (x2 - 20) + " " + y2 + "," + x2 + " " + y2 + '"/>';
    }));
    $("#workCanvas").innerHTML = note + '<div class="history-frame" tabindex="0" aria-label="History timeline"><div class="history-world" data-width="' + width + '" data-height="' + height + '">' +
      '<svg class="graph-connections" width="' + width + '" height="' + height + '" aria-hidden="true">' + edges + "</svg>" +
      days.map((d, i) => '<h4 class="history-day" data-day="' + d.day + '" data-x="' + (20 + i * HISTORY_COLUMN) + '">' + d.day + "</h4>").join("") +
      dated.map((t) => {
        const at = new Date(stampMs(t.completed_at)).toISOString();
        return '<button class="history-item state-done" data-focus="' + esc(t.task_id) + '" data-task-id="' + esc(t.task_id) +
          '" data-completed-at="' + esc(t.completed_at) + '" data-day="' + at.slice(0, 10) + '" data-x="' + place[t.task_id][0] + '" data-y="' + place[t.task_id][1] +
          '" aria-label="' + esc(taskLabel(t)) + ", finished " + at.slice(0, 16).replace("T", " ") + ' UTC, show in graph"><span>' + esc(taskLabel(t)) +
          '</span><time datetime="' + esc(t.completed_at) + '">' + at.slice(11, 16) + "</time></button>";
      }).join("") + "</div></div>";
    const world = $(".history-world");
    world.style.width = width + "px";
    world.style.height = height + "px";
    world.querySelectorAll("[data-x]").forEach((n) => { n.style.left = n.dataset.x + "px"; if (n.dataset.y) n.style.top = n.dataset.y + "px"; });
    // Open on the most recent work.
    const frame = $(".history-frame");
    frame.scrollLeft = frame.scrollWidth;
  }

  // ---- inspector ----------------------------------------------------------
  function section(name, title, body, extra) {
    return '<details data-section="' + name + '"' + (openSections.has(name) ? " open" : "") + "><summary>" + title +
      (extra || "") + '</summary><div data-facts="' + name + '">' + body + "</div></details>";
  }

  function taskDetails(t) {
    const [, label] = stateOf(t);
    const deps = prereqs(t);
    return '<div class="inline-details">' +
      '<div class="task-id">' + esc(t.issue_id || t.task_id) + ' <span class="muted">· ' + esc(label) + "</span></div>" +
      '<div class="next-action" data-facts="next">' + nextActionHTML(t) + "</div>" +
      '<div class="dependency-list"><span class="muted">' + (deps.length ? "Prerequisites" : "No prerequisites") + "</span>" +
      deps.map((d) => { const [c, l] = stateOf(d); return '<button class="relation state-' + c + '" data-task="' + esc(d.task_id) + '" title="' + esc(l) + '" aria-label="' + esc(taskLabel(d)) + ", " + esc(l) + '"><span>' + esc(taskLabel(d)) + "</span></button>"; }).join("") +
      "</div>" +
      '<details data-section="plan"' + (openSections.has("plan") ? " open" : "") + "><summary>Scope &amp; acceptance</summary>" + planHTML(t) + "</details>" +
      section("delivery", "Delivery &amp; evidence", deliveryHTML(t)) +
      section("worker", "Worker &amp; attempt", workerHTML(t)) +
      section("history", "History", historyHTML(t)) +
      (t.linear_url ? '<a class="linear-link" href="' + esc(t.linear_url) + '" target="_blank" rel="noopener noreferrer">Open in Linear ↗</a>' : "") +
      "</div>";
  }

  function planHTML(t) {
    const plan = t.plan;
    // With task edits enabled the editor (task_editor.js) fills the slot,
    // including the "planned outside the dashboard" note for plan-less tasks.
    if (CONFIG.editable) return '<div data-editor-slot></div>';
    if (!plan) return '<p class="muted">Planned outside the dashboard (issue or packet); edit it in Linear.</p>';
    return '<dl class="detail-grid"><dt>Scope</dt><dd>' + esc(plan.scope || "None") + "</dd><dt>Acceptance</dt><dd>" + esc(plan.acceptance || "None") + "</dd>" +
      "<dt>Priority</dt><dd>" + esc(plan.priority === null || plan.priority === undefined ? "None" : plan.priority) + "</dd></dl>" +
      '<p class="muted">Editing ' + unavailable("task edits are not enabled for this session") + "</p>";
  }

  function explainFor(t) {
    if (!t.issue_id) return null;
    return load(facts.explain, t.issue_id, "/dashboard/api/explain/" + encodeURIComponent(t.issue_id), () => refreshFacts(t.task_id));
  }
  function evidenceFor(t) {
    const p = projectOf(t.task_id);
    if (!t.issue_id || !p) return null;
    const key = p.project_key + "/" + t.issue_id;
    return load(facts.evidence, key, "/dashboard/api/tasks/" + encodeURIComponent(p.project_key) + "/" + encodeURIComponent(t.issue_id) + "/evidence", () => refreshFacts(t.task_id));
  }

  function nextActionHTML(t) {
    const owner = t.owner_role || (t.owner_session ? "Worker" : "Harness");
    if (!t.issue_id) return "<span>" + esc(owner) + "</span><strong>" + esc(t.readiness_reason || stateOf(t)[1]) + "</strong>";
    const entry = explainFor(t);
    if (pending(entry)) return "<span>" + esc(owner) + "</span><strong>" + (t.readiness_reason ? esc(t.readiness_reason) : "Loading…") + "</strong>";
    if (entry.error) return "<span>" + esc(owner) + "</span><strong>" + (t.readiness_reason ? esc(t.readiness_reason) : "") + "</strong> " + unavailable(entry.error);
    const next = (entry.data.explain || {}).next || {};
    // INFRA-567: a done card shows the merge facts (its ``reason``, e.g.
    // "merged #456 as 4a830de8 on 2026-09-23 (CI resolved)"), not the
    // active-task "Next" line -- "nothing to do" has nothing to show. No
    // leading stage badge here: the subtitle above already says "Done",
    // so a second "done" badge would be the same duplicate status the
    // one-status-line rule forbids ("Done" + "done").
    if (next.stage === "done") {
      return "<strong>" + esc(next.reason || "done") + "</strong>";
    }
    return "<span>" + esc(next.stage || owner) + "</span><strong>" + esc(next.line || next.reason || "No action recorded") + "</strong>" +
      (next.command ? '<code class="mono">' + esc(next.command) + "</code>" : "");
  }

  function deliveryHTML(t) {
    if (!t.issue_id) return snapshotList(t.evidence, t.evidence_available, "evidence", t.evidence_unavailable);
    const ex = explainFor(t);
    const ev = evidenceFor(t);
    const rows = factOr(ex, (data) => {
      const e = data.explain || {};
      // explain lists reviews, pull requests, CI and claims newest first.
      const review = first(e.reviews);
      const pr = first(e.pull_requests);
      const ci = first(e.ci);
      const shas = e.candidate_shas || [];
      const lease = e.lease;
      return '<dl class="detail-grid">' +
        '<dt>Candidate</dt><dd class="mono">' + esc((lease && lease.submitted_candidate_sha) || first(shas) || "Not submitted") + "</dd>" +
        "<dt>Review</dt><dd>" + (review ? esc(review.state) + (review.reason ? " · " + esc(review.reason) : "") : "None") + "</dd>" +
        "<dt>Integration</dt><dd>" + (pr ? "PR #" + esc(pr.pr_number) + " · " + esc(pr.state) : "Not opened") + "</dd>" +
        "<dt>CI</dt><dd>" + (ci ? esc(ci.state) + (ci.reason ? " · " + esc(ci.reason) : "") : "Not observed") + "</dd>" +
        "</dl>";
    }, "Delivery status");
    const items = factOr(ev, (data) => {
      const candidate = (data.candidates || []).find((c) => c.latest) || last(data.candidates);
      const list = candidate ? candidate.items || [] : [];
      const activation = list.find((i) => /activat/.test(String(i.kind)));
      return '<dl class="detail-grid"><dt>Activation</dt><dd>' + (activation ? esc(activation.state || activation.status) : "Not observed") + "</dd></dl>" +
        (list.length ? '<ul class="fact-list">' + list.map((i) => "<li>" + esc(i.label || i.kind) + (i.state ? " · " + esc(i.state) : "") +
          (i.link ? ' <a href="' + esc(i.link) + '" rel="noreferrer" target="_blank">open</a>' : "") + "</li>").join("") + "</ul>" : "");
    }, "Evidence");
    // The INFRA-354 task page carries the full evidence and its contextual
    // actions, and is readable wherever the dashboard itself is.
    const owner = projectOf(t.task_id);
    const page = "/dashboard/tasks/" + encodeURIComponent(owner ? owner.project_key : projectKey) + "/" + encodeURIComponent(t.issue_id);
    return rows + items + '<div class="actions"><a class="text-link" href="' + esc(page) + '">Evidence and actions</a>' +
      '<button class="small" data-view="delivery">Open delivery</button></div>';
  }

  function workerHTML(t) {
    if (!t.issue_id) {
      return '<dl class="detail-grid"><dt>Owner</dt><dd>' + esc(t.owner_role || "None") + "</dd>" +
        "<dt>Session</dt><dd>" + esc(t.owner_session || "None") + "</dd>" +
        "<dt>Claims</dt><dd>" + (t.claims_available === false ? unavailable("claims source") : esc((t.claims || []).join(", ") || "None")) + "</dd></dl>";
    }
    const ex = explainFor(t);
    const ev = evidenceFor(t);
    const claim = factOr(ex, (data) => {
      const e = data.explain || {};
      const c = first(e.claims);
      const lease = e.lease;
      return '<dl class="detail-grid"><dt>Worker</dt><dd>' + (c ? esc(c.role) + " · " + esc(c.cell_id) : "Not claimed") + "</dd>" +
        "<dt>Session</dt><dd>" + esc((c && c.seat && (c.seat.session_id || c.seat.state)) || t.owner_session || "None") + "</dd>" +
        '<dt>Branch</dt><dd class="mono">' + esc((lease && lease.branch) || "None") + "</dd>" +
        "<dt>Claims</dt><dd>" + esc((t.claims || []).join(", ") || "None") + "</dd></dl>";
    }, "Claim");
    const attempt = factOr(ev, (data) => {
      const a = last(data.attempts);
      return '<dl class="detail-grid"><dt>Attempt</dt><dd class="mono">' + (a ? esc(a.assignment_id) + " · " + esc(a.state || a.status) : "None") + "</dd></dl>";
    }, "Attempt");
    return claim + attempt + '<div class="actions"><button class="small" data-view="workers">Open worker</button></div>';
  }

  function historyHTML(t) {
    if (!t.issue_id) return snapshotList(t.history, t.history_available, "history", t.history_unavailable);
    return factOr(evidenceFor(t), (data) => {
      const list = (data.history || []).slice(-20).reverse().map((h) => ({ at: h.occurred_at, text: String(h.event_type).replace(/_/g, " ") + (h.actor ? " · " + h.actor : "") }));
      return list.length ? historyList(list) + (data.history_truncated ? '<p class="muted">Older events omitted.</p>' : "") : "<p>No recorded events.</p>";
    }, "History");
  }
  // A task with no Linear issue has only what the snapshot carries: an
  // explicit ``*_available: false`` says the source is unavailable, which is
  // never shown as a confirmed-empty list.
  function snapshotList(list, available, noun, reason) {
    const title = noun.charAt(0).toUpperCase() + noun.slice(1);
    if (available === false || !Array.isArray(list)) return '<p class="fact-line">' + title + " unavailable" + (reason ? ": " + esc(reason) : "") + ".</p>";
    if (!list.length) return '<p class="fact-line">No ' + noun + " recorded.</p>";
    return historyList(list.slice(-20).reverse().map((e) => ({ at: e.at, text: [e.label, e.ref].filter(Boolean).join(" · ") })));
  }
  function historyList(list) {
    return list.map((e) => '<p class="history-line"><small>' + esc(when(e.at)) + "</small>" + esc(e.text) + "</p>").join("");
  }

  // Facts arrived: refill only the fact regions of the open inspector (its
  // <details> and the editor keep their state), then relayout.
  function refreshFacts(taskId) {
    if (taskId !== selected || view !== "work") return;
    const t = getTask(taskId);
    const root = document.querySelector("#task-expanded-content, .inline-row-details");
    if (!t || !root) return;
    const fill = { next: nextActionHTML, delivery: deliveryHTML, worker: workerHTML, history: historyHTML };
    Object.keys(fill).forEach((name) => {
      const node = root.querySelector('[data-facts="' + name + '"]');
      if (node) node.innerHTML = fill[name](t);
    });
    if (lens === "graph") layoutGraph();
  }

  function mountEditor(p) {
    const Editor = window.HermesTaskEditor && window.HermesTaskEditor.Editor;
    if (!CONFIG.editable || !Editor || !Editor.core || !selected) return;
    const t = getTask(selected);
    const host = document.querySelector("#task-expanded-content, .inline-row-details");
    const owner = t && projectOf(t.task_id);
    if (!t || !host || !owner) return;
    Editor.update(host, owner, t);
    void p;
  }

  // ---- Projects -----------------------------------------------------------
  function projectsList() {
    return loadOne("projects", "/dashboard/api/projects", () => { if (view === "projects") requestRender(); });
  }

  function projectRows(entry) {
    if (entry.error) {
      return '<p class="notice"><strong>Project registry ' + unavailable(entry.error) + "</strong>Showing the projects the work graph reports.</p>" +
        projects().map((p) => '<div class="project-row" data-project-key="' + esc(p.project_key) + '"><div class="row-main"><button class="text-button" data-project="' + esc(p.project_key) + '">' + esc(p.project_key) + '</button></div><span class="muted">Registry unavailable</span></div>').join("");
    }
    const list = (entry.data && entry.data.projects) || [];
    if (!list.length) return '<div class="empty">No projects registered.</div>';
    return list.map((item) => {
      const key = item.key || item.project_key;
      const archived = item.state === "archived";
      const ops = operationFacts(item.operations);
      const op = ops.latest;
      return '<div class="project-row" data-project-key="' + esc(key) + '"><div class="row-main"><button class="text-button" data-project="' + esc(key) + '">' + esc(item.name || key) + "</button>" +
        '<span class="row-facts"><span class="mono">' + esc(item.repo_path || "") + "</span>" + (op ? "<span>Last operation: " + esc(op.kind || "") + " " + esc(op.state || "") + "</span>" : "") + "</span></div>" +
        '<span class="muted">' + (archived ? "Archived" : esc(item.state || "")) + "</span>" +
        '<details class="more-menu"><summary aria-label="Actions for ' + esc(key) + '">···</summary><div>' +
        '<button data-project-settings="' + esc(key) + '">Settings</button>' +
        (archived ? "" : '<button data-project-start="' + esc(key) + '">Start workers</button>') +
        (ops.resumable ? '<button data-operation-resume="' + esc(ops.resumable.operation_id) + '">Resume start workers</button>' : "") +
        (archived ? '<button data-project-restore="' + esc(key) + '" data-revision="' + esc(item.revision) + '">Restore</button>'
          : '<button data-project-archive="' + esc(key) + '">Archive</button>') +
        "</div></details></div>";
    }).join("");
  }

  function renderProjects() {
    const entry = projectsList();
    $("#page").innerHTML = head('<jo-button variant="outline" size="sm" data-action="add-project">+ Project</jo-button>') +
      '<div class="content project-list">' + (pending(entry) ? '<div class="empty">Loading…</div>' : projectRows(entry)) + "</div>";
  }

  function registryItem(key) {
    const data = facts.projects && facts.projects.data;
    return ((data && data.projects) || []).find((item) => (item.key || item.project_key) === key) || null;
  }

  // Bumped by every dialog opened and every close, so an asynchronous
  // answer (the archive preview) fills only the dialog that asked for it.
  let modalSeq = 0;
  function openModal(title, body, footer) {
    modalSeq += 1;
    $("#modal").innerHTML = '<div class="modal-head"><h2 id="modalTitle">' + title + '</h2><button class="ghost small" data-action="close-modal" aria-label="Close dialog">✕</button></div>' +
      '<div class="modal-body">' + body + '</div><div class="modal-foot"><button data-action="close-modal">Cancel</button>' + (footer || "") + "</div>";
    if (!$("#modal").open) $("#modal").showModal();
  }

  function refusalText(error) {
    return (error && (error.message || error.code)) || "Not saved";
  }

  function afterProjectWrite(message) {
    facts.projects = null;
    // INFRA-615: an archived project leaves the snapshot (and the
    // sidebar); fetch it now rather than waiting for the next poll.
    poll();
    $("#modal").close();
    view = "projects";
    render();
    notify(message);
  }

  function projectModal() {
    openModal("New project",
      '<form id="projectForm"><div class="field"><label for="projectKey">Project key</label><input id="projectKey" required placeholder="e.g. PORTAL" autocomplete="off"></div>' +
      '<div class="field"><label for="projectRepo">Repository / workspace</label><input id="projectRepo" required placeholder="~/Work/customer-portal" autocomplete="off"></div>' +
      '<details class="form-options"><summary>More options</summary><div class="two-fields">' +
      '<div class="field"><label for="projectBranch">Branch</label><input id="projectBranch" placeholder="main" autocomplete="off"></div>' +
      '<div class="field"><label for="projectProfile">Development profile</label><input id="projectProfile" placeholder="Default profile" autocomplete="off"></div></div>' +
      '<div class="field"><label for="projectLinear">Linear project</label><input id="projectLinear" placeholder="Optional" autocomplete="off"><span class="muted">Recorded at registration; changing it later is unavailable (no operation owns Linear project mapping yet).</span></div></details>' +
      '<div id="formError" class="error" role="alert"></div></form>',
      '<button class="primary" type="submit" form="projectForm">Add project</button>');
    const key = newKey();
    $("#projectForm").onsubmit = (event) => {
      event.preventDefault();
      const body = {
        project_key: $("#projectKey").value.trim(),
        repo_path: $("#projectRepo").value.trim(),
        integration_branch: $("#projectBranch").value.trim() || "main",
        idempotency_key: key,
      };
      const linear = $("#projectLinear").value.trim();
      const profile = $("#projectProfile").value.trim();
      if (linear) body.linear_project = linear;
      if (profile) body.profile_alias = profile;
      if (!body.project_key || !body.repo_path) return;
      $("#formError").textContent = "Adding…";
      postJSON("/dashboard/api/projects", body).then(() => afterProjectWrite("Project added. Workers have not been started."),
        (error) => { $("#formError").textContent = refusalText(error); });
    };
  }

  function projectSettings(key) {
    const item = registryItem(key);
    const row = (label, value) => "<dt>" + label + "</dt><dd>" + value + "</dd>";
    openModal("Project settings",
      '<dl class="detail-grid">' + row("Project", esc(key)) +
      (item ? row("Repository", '<span class="mono">' + esc(item.repo_path || "") + "</span>") + row("Branch", esc(item.integration_branch || "")) +
          row("State", esc(item.state || "") + (item.configured ? "" : " · not in projects.yaml")) + row("Revision", esc(item.revision)) +
          ((item.drift || []).length ? row("Drift", esc(item.drift.join(", "))) : "") +
          row("Linear project", esc(item.linear_project || "None") + ' <span class="muted">(changing it is ' + unavailable("no operation owns Linear project mapping yet") + ")</span>")
        : row("Registry", unavailable(facts.projects && facts.projects.error ? facts.projects.error : "not loaded")) +
          row("Linear project", unavailable("no operation owns Linear project mapping yet"))) + "</dl>" +
      (CONFIG.projects_console ? '<p class="muted"><a href="/console/projects/' + encodeURIComponent(key) + '">Open the project console</a></p>' : ""), "");
  }

  function startProject(key) {
    postJSON("/dashboard/api/projects/" + encodeURIComponent(key) + "/start", { idempotency_key: newKey() })
      .then((data) => { facts.projects = null; render(); notify(data && data.observed ? "Workers started." : "Start requested; not yet observed."); },
        (error) => notify("Not started: " + refusalText(error)));
  }

  function resumeOperation(id) {
    postJSON("/dashboard/api/projects/operations/" + encodeURIComponent(id) + "/resume", {})
      .then(() => { facts.projects = null; render(); notify("Operation resumed."); }, (error) => notify("Not resumed: " + refusalText(error)));
  }

  function restoreProject(key, revision) {
    postJSON("/dashboard/api/projects/" + encodeURIComponent(key) + "/restore", { expected_revision: Number(revision), idempotency_key: newKey() })
      .then(() => { facts.projects = null; poll(); render(); notify("Project restored."); }, (error) => notify("Not restored: " + refusalText(error)));
  }

  function archiveProject(key) {
    openModal("Remove " + esc(key) + " from active projects?", '<p class="muted">Loading the archive preview…</p>', "");
    const request = modalSeq;
    const current = () => request === modalSeq && $("#modal").open;
    getJSON("/dashboard/api/projects/" + encodeURIComponent(key) + "/archive-preview").then((data) => {
      if (!current()) return;
      const preview = (data && data.preview) || data || {};
      const effects = preview.effects || [];
      // INFRA-615: archive refuses while open Harness pull
      // requests or running work remain; the dialog lists them and keeps
      // the confirm button disabled.
      const active = preview.active_work || [];
      openModal("Remove " + esc(key) + " from active projects?",
        '<div class="notice"><strong>Archive and retain its history</strong>' +
        (effects.length ? '<ul class="preview-effects">' + effects.map((e) => "<li>" + esc(e) + "</li>").join("") + "</ul>" : "No source or external data is deleted.") + "</div>" +
        (active.length ? '<div class="archive-blockers"><p><strong>Cannot archive yet:</strong> ' + active.length + " item(s) still active.</p>" +
          '<ul class="preview-effects">' + active.slice(0, 20).map((b) => "<li>" + esc(b.kind) + " " + esc(b.identity) + (b.detail ? " — " + esc(b.detail) : "") + "</li>").join("") + "</ul></div>" : "") +
        '<div id="formError" class="error" role="alert"></div>',
        '<button class="danger" id="confirmArchive"' + (active.length ? " disabled" : "") + ">Archive project</button>");
      const idem = newKey();
      $("#confirmArchive").onclick = () => {
        $("#formError").textContent = "Archiving…";
        postJSON("/dashboard/api/projects/" + encodeURIComponent(key) + "/archive", {
          expected_revision: Number(preview.revision), preview_digest: preview.digest || "", idempotency_key: idem,
        }).then(() => afterProjectWrite("Project archived; source and history retained."),
          (error) => { $("#formError").textContent = refusalText(error); });
      };
    }, (error) => {
      if (!current()) return;
      openModal("Archive " + esc(key), "<p>Archive preview " + unavailable(error && error.code) + "</p><p class=\"muted\">Nothing was changed.</p>", "");
    });
  }

  // ---- Workers --------------------------------------------------------------
  function renderWorkers(p) {
    const board = boardFor(p);
    const status = loadOne("status", "/dashboard/api/status", () => { if (view === "workers") requestRender(); });
    const seats = factOr(board, (data) => {
      const list = (data.board && data.board.seats) || [];
      if (!list.length) return '<div class="empty-inline">No worker seats for this project.</div>';
      return list.map((s) => '<div class="project-row" data-seat="' + esc(s.cell_id) + '"><div class="row-main"><h3>' + esc(s.role || "Worker") + '</h3><span class="muted">' + esc(s.cell_id) + (s.account ? " · " + esc(s.account) : "") + "</span></div>" +
        "<span>" + esc(s.state || "") + (s.busy ? " · busy" : "") + "</span>" +
        '<details class="more-menu"><summary aria-label="Manage ' + esc(s.role || s.cell_id) + '">···</summary><div><button data-worker-replace="' + esc(s.cell_id) + '">Replace</button></div></details></div>').join("");
    });
    const system = factOr(status, (data) => {
      const s = data.system_state || {};
      const r = data.resources;
      return '<ul class="fact-list"><li>System: ' + esc(s.phase || s.intent || "unknown") + (s.execution_allowed === false ? " · execution held" : "") + (s.reason ? " · " + esc(s.reason) : "") + "</li>" +
        "<li>Resources: " + (r ? esc(r.band) + " · " + esc(r.available_memory_gib) + "/" + esc(r.total_memory_gib) + " GiB free · load " + esc(r.load_one) : unavailable("not reported")) + "</li>" +
        (data.workers || []).map((w) => "<li>" + esc(w.worker_alias) + " · " + esc(w.project_alias) + " · " + esc(w.state) + " · " + esc(age(w.age_seconds)) + (w.context_band ? " · context " + esc(w.context_band) : "") + "</li>").join("") +
        (data.stalls || []).map((s2) => "<li>Stalled: " + esc(s2.worker_alias) + " · " + esc(s2.stall_summary) + "</li>").join("") + "</ul>";
    });
    const queue = factOr(status, (data) => {
      const list = (data.queue || []).filter((q) => !p || !q.project_alias || q.project_alias === p.project_key);
      return list.length ? '<ul class="fact-list">' + list.map((q) => "<li>" + esc(q.issue_alias) + " · " + esc(q.state) + " · " + esc(age(q.age_seconds)) + "</li>").join("") + "</ul>" : '<p class="muted">Queue empty.</p>';
    });
    $("#page").innerHTML = head('<button data-view="work">Back to graph</button>') +
      '<div class="content project-list">' + seats +
      '<details data-section="capacity"' + (openSections.has("capacity") ? " open" : "") + "><summary>Capacity &amp; queue</summary><div class=\"worker-facts\">" +
      "<span>Workers</span><span>" + (p && p.worker_limit !== null && p.worker_limit !== undefined ? "Observed occupancy: " + esc(p.worker_count) + " · configured capacity: " + esc(p.worker_limit) : unavailable("no worker limit reported")) + "</span>" +
      "<span>Queue</span><span>" + queue + "</span></div></details>" +
      '<h3 class="section-title">System</h3>' + system +
      '<h3 class="section-title">Jobs</h3>' + jobsHTML() +
      "</div>";
  }

  // The INFRA-559 background jobs, from GET /dashboard/api/jobs (the same
  // read_job_rows the ``board`` CLI renders). A row jobs.yaml no longer
  // names is history, not a live schedule, and says so.
  function jobsHTML() {
    if (!CONFIG.jobs) return '<p data-block="jobs">' + unavailable("the jobs read is not wired") + "</p>";
    const entry = loadOne("jobs", "/dashboard/api/jobs", () => { if (view === "workers") requestRender(); });
    return '<div data-block="jobs">' + factOr(entry, (data) => {
      const rows = data.jobs || [];
      const warning = data.jobs_error ? '<p class="notice">jobs.yaml ' + unavailable(data.jobs_error) + "</p>" : "";
      if (!rows.length) return warning + '<p class="muted">No background jobs recorded.</p>';
      return warning + '<ul class="fact-list">' + rows.map((job) => '<li data-job="' + esc(job.name) + '"' + (job.configured === false ? ' data-unconfigured="true"' : "") + ">" +
        esc(job.name) + " · " + esc(job.kind) + " · " + esc(job.schedule) +
        (job.running_pid ? " · running" : job.last_outcome ? " · last " + esc(job.last_outcome) : " · never run") +
        (job.next_run_at ? " · next " + esc(job.next_run_at) : "") +
        (job.configured === false ? ' · <span class="unavailable">No longer configured</span>' : "") + "</li>").join("") + "</ul>";
    }) + "</div>";
  }

  // ---- Delivery -------------------------------------------------------------
  const STAGES = [["queued_ready", "Ready", "planned"], ["queued_not_ready", "Waiting", "blocked"], ["claimed", "Building", "working"],
    ["in_review", "In review", "review"], ["merged", "Merged", "done"], ["blocked", "Blocked", "blocked"]];

  function renderDelivery(p) {
    const board = boardFor(p);
    const body = !p ? '<div class="empty">No projects.</div>' : factOr(board, (data) => {
      const b = data.board || {};
      const sections = b.sections || {};
      const taskFor = (issue) => { const t = getTask(issue); return t ? t.task_id : ""; };
      const rows = STAGES.map(([stage, title, pill]) => {
        const list = sections[stage] || [];
        if (!list.length) return "";
        return '<h3 class="section-title">' + title + ' <span class="muted">' + list.length + "</span></h3>" + list.map((row) => {
          const id = taskFor(row.issue_id);
          const t = id ? getTask(id) : null;
          return '<div class="project-row delivery-row" data-stage="' + stage + '">' +
            (id ? '<button class="text-button" data-task="' + esc(id) + '">' + esc(t ? taskLabel(t) : row.issue_id) + "</button>" : '<span class="mono">' + esc(row.issue_id) + "</span>") +
            '<span class="pill ' + pill + '">' + title + "</span>" +
            // INFRA-567: row.reason already carries the full status text
            // (for a merged/done row, the merge facts themselves, e.g.
            // "merged #456 as 4a830de8 on 2026-09-23 (CI resolved)") --
            // appending row.next here used to print its own redundant
            // "nothing to do" right after those facts.
            '<span class="subline">' + esc(row.issue_id) + (row.reason ? " · " + esc(row.reason) : "") + "</span></div>";
        }).join("");
      }).join("");
      const decisions = (b.decisions || []).map((d) => '<div class="project-row delivery-row"><span>' + esc(d.question) + '</span><span class="pill blocked">Decision</span><span class="subline">' + esc(d.issue_id || "") + (d.answer_command ? ' · <code class="mono">' + esc(d.answer_command) + "</code>" : "") + "</span></div>").join("");
      const fences = (b.fences || []).map((f) => '<div class="project-row delivery-row"><span>' + esc(f.detail || f.kind) + '</span><span class="pill blocked">' + esc(f.kind) + '</span><span class="subline">' + esc(f.identity || "") + "</span></div>").join("");
      return (decisions || fences ? '<h3 class="section-title">Needs attention</h3>' + decisions + fences : "") +
        (rows || '<div class="empty-inline">Nothing in delivery for this project.</div>');
    });
    $("#page").innerHTML = head('<button data-view="work">Back to graph</button>') + '<div class="content project-list">' + body + "</div>";
  }

  // ---- Settings -------------------------------------------------------------
  function renderSettings() {
    const rollout = CONFIG.profiles_console === false
      ? { data: null, error: "profile rollout not wired", at: 1 }
      : loadOne("rollout", "/dashboard/api/profile-rollout", () => { if (view === "settings") requestRender(); });
    const body = factOr(rollout, (data) => {
      const templates = data.templates || [];
      const workers = data.workers || [];
      // INFRA-515: selected-worker rows are current per worker; the
      // broadcast "latest rollout" line ignores them and lists them apart.
      const current = (data.rollouts || []).find((r) => r.current && !r.target_seat_id) || last(data.rollouts);
      const replacements = (data.rollouts || []).filter((r) => r.current && r.target_seat_id && r.action === "apply");
      // A desired worker not yet running (no effective record) is pending too.
      const drift = workers.filter((w) => w.desired && (!w.effective || w.desired.model !== w.effective.model || w.desired.runtime !== w.effective.runtime)).length;
      return '<div class="settings-simple"><div class="worker-facts">' +
        (templates.length ? templates.map((t) => "<span>" + esc(t.role || t.template) + "</span><span>" + esc([t.runtime, t.model, t.effort].filter(Boolean).join(" · ")) + "</span>").join("")
          : "<span>Profile</span><span>" + unavailable(data.topology_invalid ? "topology invalid" : "no templates loaded") + "</span>") +
        "</div>" +
        '<details data-section="rollout"' + (openSections.has("rollout") ? " open" : "") + "><summary>Rollout " + (drift ? "· Pending" : "· In sync") + "</summary>" +
        "<p>Configured " + esc(data.desired_revision) + " · " + (current ? "Latest rollout " + esc(current.status) + (current.failure_reason ? " (" + esc(current.failure_reason) + ")" : "") : "No rollout recorded") + "</p>" +
        (replacements.length ? '<ul class="fact-list" data-section="replacements">' + replacements.map((r) => "<li>Replace " + esc(r.target_seat_id) + " · " + esc(r.target_role) + " · " + esc(r.target_project_key) + " · " + esc(r.status) + (r.failure_reason ? " (" + esc(r.failure_reason) + ")" : "") + "</li>").join("") + "</ul>" : "") +
        (workers.length ? '<ul class="fact-list">' + workers.map((w) => "<li>" + esc(w.seat_id) + " · " + esc(w.role) + " · desired " + esc(w.desired && w.desired.model) + " · running " + esc(w.effective && w.effective.model) + "</li>").join("") + "</ul>" : "") +
        "</details></div>";
    });
    $("#page").innerHTML = head('<button data-view="work">Back to graph</button>') +
      '<div class="content settings-simple">' + body +
      '<h3 class="section-title">Linear</h3><p>Linear project mapping ' + unavailable("no operation owns it yet") + "</p>" +
      '<p class="row-facts">' + (CONFIG.profiles_console ? '<a href="/console/profiles">Change the development profile</a>' : "") +
      '<a href="/console">Operations console</a>' + (CONFIG.projects_console ? '<a href="/console/projects">Project console</a>' : "") + "</p></div>";
  }

  // ---- events -------------------------------------------------------------
  let focusAfter = "";
  function select(taskId) {
    selected = taskId;
    if (view !== "work") {
      const owner = projectOf(taskId);
      if (owner) projectKey = owner.project_key;
      view = "work";
      render();
    } else if (lens !== "graph") render();
    else renderCanvas();
    // The toggle was re-rendered: keep keyboard focus on the same task.
    const id = taskId || focusAfter;
    const toggle = id && document.querySelector('#page .node-toggle[data-task="' + CSS.escape(id) + '"]');
    if (toggle) toggle.focus({ preventScroll: true });
  }

  document.addEventListener("click", (event) => {
    const b = event.target.closest("button,jo-button,[data-task]");
    if (!b || b.closest(".task-plan")) return;
    const d = b.dataset;
    if (d.view) { view = d.view; render(); return; }
    if (d.project) { projectKey = d.project; selected = ""; focusId = ""; view = "work"; render(); return; }
    if (d.focus) { focusId = d.focus; selected = d.focus; lens = "graph"; view = "work"; render(); return; }
    if (d.doneCluster) {
      if (expandedDone.has(d.doneCluster)) expandedDone.delete(d.doneCluster);
      else expandedDone.add(d.doneCluster);
      renderCanvas();
      return;
    }
    if (d.task) { focusAfter = d.task; select(selected === d.task && b.classList.contains("node-toggle") ? "" : d.task); focusAfter = ""; return; }
    if (d.lens) { lens = d.lens; render(); return; }
    if (d.projectSettings) { projectSettings(d.projectSettings); return; }
    if (d.projectStart) { startProject(d.projectStart); return; }
    if (d.projectArchive) { archiveProject(d.projectArchive); return; }
    if (d.projectRestore) { restoreProject(d.projectRestore, d.revision); return; }
    if (d.operationResume) { resumeOperation(d.operationResume); return; }
    if (d.workerReplace) {
      openModal("Replace " + esc(d.workerReplace),
        "<p>Worker replacement " + unavailable("no operation owns worker replacement yet") + '</p><p class="muted">Nothing was changed. Assignments, source and claims stay with their tasks.</p>', "");
      return;
    }
    switch (d.action) {
      case "show-attention": {
        const p = currentProject();
        const first = attentionTasks(p)[0];
        if (first) select(first.task_id);
        else { view = "delivery"; render(); }
        break;
      }
      case "add-project": projectModal(); break;
      case "edit-project": projectSettings(projectKey); break;
      case "add-task": addTask(); break;
      case "close-modal": $("#modal").close(); break;
      case "zoom-in": zoom = Math.min(1.6, zoom + 0.1); applyZoom(); break;
      case "zoom-out": zoom = Math.max(0.4, zoom - 0.1); applyZoom(); break;
      case "fit": fitGraph(); break;
      case "clear-focus": focusId = ""; render(); break;
      case "graph-all": graphMode = "all"; render(); break;
      case "graph-frontier": graphMode = "auto"; render(); break;
      default: break;
    }
  });

  function addTask() {
    const Editor = window.HermesTaskEditor && window.HermesTaskEditor.Editor;
    const holder = $("#taskCreate");
    if (!CONFIG.editable || !Editor || !Editor.core || !holder) {
      notify("Adding tasks is unavailable: task edits are not enabled for this session.");
      return;
    }
    Editor.openCreate(holder, projectKey, null);
  }

  document.addEventListener("toggle", (event) => {
    const node = event.target;
    if (!node.matches || !node.matches("details[data-section]")) return;
    if (node.open) openSections.add(node.dataset.section);
    else openSections.delete(node.dataset.section);
    if (node.closest(".graph-node")) layoutGraph();
  }, true);

  document.addEventListener("change", (event) => {
    const node = event.target;
    if (!node.matches || !node.matches("select[data-filter]")) return;
    filters[node.dataset.filter] = node.value;
    render();
  });

  document.addEventListener("focusout", () => {
    if (pendingRender) setTimeout(() => { if (pendingRender && canRerender()) render(); }, 0);
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || event.defaultPrevented || $("#modal").open) return;
    if (event.target.matches && event.target.matches("input,textarea,select")) return;
    if (!selected) return;
    selected = "";
    if (view === "work") renderCanvas();
  });

  $("#search").addEventListener("input", (event) => {
    query = event.target.value;
    if (view !== "work") view = "work";
    render();
  });
  window.addEventListener("resize", () => { if (view === "work" && lens === "graph") fitGraph(); });

  // ---- live refresh ---------------------------------------------------------
  function snapshotUrl() {
    return "/dashboard/snapshot.json" + (CONFIG.projects ? "?projects=" + encodeURIComponent(CONFIG.projects) : "");
  }

  // The change key: the snapshot with every field that moves on each poll
  // without the work changing (generated_at, graph_as_of, cursor -- at any
  // depth) left out, so an unchanged graph never re-renders.
  const VOLATILE_KEYS = ["generated_at", "graph_as_of", "cursor"];
  function changeKey(data) {
    return JSON.stringify(data, (name, value) => (VOLATILE_KEYS.indexOf(name) === -1 ? value : undefined));
  }

  // One snapshot read at a time, so responses land in request order and an
  // older snapshot never replaces a newer one. A poll asked for while one
  // is in flight runs once, right after it.
  let pollInflight = null;
  let pollAgain = false;
  function poll() {
    if (pollInflight) { pollAgain = true; return pollInflight; }
    pollInflight = readSnapshot().finally(() => {
      pollInflight = null;
      if (pollAgain) { pollAgain = false; poll(); }
    });
    return pollInflight;
  }

  function readSnapshot() {
    return fetch(snapshotUrl(), { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then((response) => response.text().then((text) => {
        offline = false;
        let data = null;
        let parsed = true;
        try { data = JSON.parse(text); } catch (error) { parsed = false; }
        if (!response.ok || !parsed) {
          snapshotError = !response.ok ? (data && data.code) || "http_" + response.status : "invalid_snapshot";
          liveStatus();
          if (!snapshot) requestRender();
          return;
        }
        snapshotError = null;
        const key = changeKey(data);
        if (key === snapshotKey) { liveStatus(); return; }
        snapshotKey = key;
        applySnapshot(data);
      }), () => {
        offline = true;
        liveStatus();
      });
  }

  // A new snapshot: re-render unless the operator is typing (then only the
  // open editor takes the committed values of fields without a draft, and
  // the page re-renders once focus leaves).
  function applySnapshot(data) {
    snapshot = data;
    byId = index();
    if (canRerender()) { render(); return; }
    pendingRender = true;
    liveStatus();
    const p = currentProject();
    if (p && view === "work") mountEditor(p);
  }

  function start() {
    const Editor = window.HermesTaskEditor && window.HermesTaskEditor.Editor;
    if (CONFIG.editable && Editor) {
      Editor.init(CONFIG, {
        // The one CSRF token holder: task writes read and refresh the SAME
        // token project writes use (postJSON above).
        csrf: { token: () => csrf, refresh: refreshCsrf },
        relayout: () => { if (view === "work" && lens === "graph") layoutGraph(); },
        refresh: () => { snapshotKey = ""; poll(); },
      });
    }
    render();
    poll();
    setInterval(() => {
      if (document.hidden) return;
      if (!pollInflight) poll();
      if (selected && view === "work") {
        const t = getTask(selected);
        if (t) { explainFor(t); evidenceFor(t); }
      }
      const p = currentProject();
      if (p && (view === "work" || view === "delivery" || view === "workers")) boardFor(p);
    }, POLL_MS);
  }

  window.hermesDashboard = { applySnapshot, displayState, stateOf, render, poll, operationFacts, changeKey, WORK_NODE_STATES };
  start();
})();
