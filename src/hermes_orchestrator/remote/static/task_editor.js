// INFRA-352 inline task editing for the live dashboard (``/dashboard?source=live``).
//
// Two layers, both on ``window.HermesTaskEditor``:
//
// * ``EditCore`` -- DOM-free save/draft/revision logic, driven by an
//   injected transport and timer so it is testable on its own:
//     - a draft saves after 3 s idle, on Enter or on blur; Escape reverts
//       an unsaved draft; Shift+Enter is a newline (the DOM layer's job);
//     - every save presents the task's ``expected_revision``; saves of one
//       task are serialized, so a response can never land out of order and
//       a slow response can never replace newer text (the draft is never
//       overwritten by a response, only compared with what was sent);
//     - every request carries a client ``request_id``; a lost response is
//       retried with the SAME id, which the server replays without a
//       second write; a create uses one id for its whole life, so rapid
//       Enter presses or retries cannot create two tasks;
//     - "Saved" is shown only for a 200 answer from Harness; a network
//       failure is "Not saved (offline)" with the draft kept;
//     - a stale revision is a conflict resolved in place (keep mine / use
//       theirs), with the draft kept;
//     - a live refresh never touches a field that has a draft.
// * ``mount``/``update`` -- the DOM binding ``console.js`` calls for each
//   task article when the page is in live, editable mode.
(function (root) {
  "use strict";

  const IDLE_MS = 3000;
  const FIELDS = ["title", "scope", "acceptance", "milestone", "priority", "parent"];
  const TEXT_FIELDS = ["title", "scope", "acceptance", "milestone"];

  function newRequestId() {
    if (root.crypto && typeof root.crypto.randomUUID === "function") {
      return root.crypto.randomUUID().replace(/-/g, "");
    }
    let id = "";
    for (let i = 0; i < 32; i += 1) id += Math.floor(Math.random() * 16).toString(16);
    return id;
  }

  function norm(name, value) {
    if (value === undefined) return null;
    if (TEXT_FIELDS.indexOf(name) !== -1) {
      if (value === null) return name === "title" ? "" : null;
      const text = String(value);
      if (name === "title") return text.trim();
      return text.trim() ? text : null;
    }
    return value === "" ? null : value;
  }

  // Key order differs between the page's embedded JSON (sorted) and a
  // refresh body, so change detection compares a key-sorted rendering.
  function stableKey(value) {
    if (Array.isArray(value)) return "[" + value.map(stableKey).join(",") + "]";
    if (value && typeof value === "object") {
      return "{" + Object.keys(value).sort()
        .map((k) => JSON.stringify(k) + ":" + stableKey(value[k])).join(",") + "}";
    }
    return JSON.stringify(value === undefined ? null : value);
  }

  function same(name, a, b) {
    return norm(name, a) === norm(name, b);
  }

  // -- EditCore -----------------------------------------------------------

  function EditCore(options) {
    this.transport = options.transport;
    this.idleMs = options.idleMs === undefined ? IDLE_MS : options.idleMs;
    this.setTimer = options.setTimer || ((fn, ms) => root.setTimeout(fn, ms));
    this.clearTimer = options.clearTimer || ((id) => root.clearTimeout(id));
    this.isOnline = options.isOnline || (() => root.navigator ? root.navigator.onLine !== false : true);
    this.onChange = options.onChange || (() => {});
    this.onSaved = options.onSaved || (() => {});
    this.tasks = new Map();
    this.creates = new Map();
  }

  EditCore.prototype.task = function (nodeId) {
    let task = this.tasks.get(nodeId);
    if (!task) {
      task = { nodeId, revision: 0, fields: new Map(), queue: [], inflight: null, notice: null, plan: null };
      this.tasks.set(nodeId, task);
    }
    return task;
  };

  EditCore.prototype.field = function (nodeId, name) {
    const task = this.task(nodeId);
    let field = task.fields.get(name);
    if (!field) {
      const value = task.plan ? task.plan[name] : null;
      field = {
        name, base: value, draft: value, status: "clean", error: null,
        remote: undefined, sent: undefined, pending: null, timer: null,
      };
      task.fields.set(name, field);
    }
    return field;
  };

  EditCore.prototype._changed = function (nodeId, name) {
    try { this.onChange(nodeId, name); } catch (error) { /* display only */ }
  };

  // A committed plan from a snapshot or a response. Older revisions are
  // ignored; clean fields adopt the committed value; a field with a draft
  // is never touched -- if the committed value moved underneath it (and it
  // is not our own in-flight value) the draft becomes a conflict.
  EditCore.prototype.observe = function (plan) {
    if (!plan || !plan.node_id) return;
    const task = this.task(plan.node_id);
    if (task.inflight) {
      task.plan = task.plan || plan;
      return; // the response owns the next revision
    }
    if (plan.revision < task.revision) return;
    const advanced = plan.revision > task.revision;
    task.plan = plan;
    task.revision = plan.revision;
    FIELDS.forEach((name) => {
      const field = task.fields.get(name);
      if (!field) return;
      const committed = plan[name];
      if (field.status === "clean" || field.status === "saved") {
        if (!same(name, field.draft, committed) || !same(name, field.base, committed)) {
          field.base = committed;
          field.draft = committed;
          this._changed(plan.node_id, name);
        }
      } else if (advanced && same(name, field.draft, committed)) {
        // The committed value IS this draft (e.g. a save whose response
        // was lost did commit): durably saved, nothing left to send.
        field.base = committed;
        field.status = "saved";
        field.pending = null;
        field.error = null;
        task.queue = task.queue.filter((queued) => queued !== name);
        this._changed(plan.node_id, name);
      } else if (advanced && field.sent !== undefined && same(name, field.sent, committed)) {
        field.base = committed; // our earlier text committed; newer draft still to save
        field.pending = null;
      } else if (advanced && !same(name, field.base, committed)) {
        field.status = "conflict";
        field.remote = committed;
        this._changed(plan.node_id, name);
      } else if (field.status === "conflict") {
        field.remote = committed;
        this._changed(plan.node_id, name);
      }
    });
  };

  EditCore.prototype.input = function (nodeId, name, value) {
    const field = this.field(nodeId, name);
    field.draft = value;
    if (field.timer !== null) { this.clearTimer(field.timer); field.timer = null; }
    if (field.status !== "conflict" && field.status !== "saving") {
      field.status = same(name, value, field.base) ? "clean" : "dirty";
      field.error = null;
    }
    if (field.status === "dirty") {
      field.timer = this.setTimer(() => { field.timer = null; this.commit(nodeId, name); }, this.idleMs);
    }
    this._changed(nodeId, name);
  };

  EditCore.prototype.commit = function (nodeId, name) {
    const task = this.task(nodeId);
    const field = this.field(nodeId, name);
    if (field.timer !== null) { this.clearTimer(field.timer); field.timer = null; }
    if (field.status === "conflict" || field.status === "saving") return;
    if (same(name, field.draft, field.base)) {
      if (field.status !== "saved") field.status = "clean";
      this._changed(nodeId, name);
      return;
    }
    if (task.queue.indexOf(name) === -1) task.queue.push(name);
    field.status = "queued";
    this._changed(nodeId, name);
    this._pump(task);
  };

  EditCore.prototype.escape = function (nodeId, name) {
    const field = this.field(nodeId, name);
    if (field.timer !== null) { this.clearTimer(field.timer); field.timer = null; }
    field.reset = true;
    if (field.status === "saving") {
      field.draft = field.sent; // already sent: not an unsaved draft
    } else if (field.status === "conflict") {
      this.resolve(nodeId, name, "theirs");
      return;
    } else {
      field.draft = field.base;
      field.status = "clean";
      field.error = null;
      field.pending = null;
      const task = this.task(nodeId);
      task.queue = task.queue.filter((queued) => queued !== name);
    }
    this._changed(nodeId, name);
  };

  EditCore.prototype.resolve = function (nodeId, name, choice) {
    const task = this.task(nodeId);
    const field = this.field(nodeId, name);
    if (field.status !== "conflict") return;
    const current = task.conflictPlan || task.plan;
    if (current && current.revision > task.revision) task.revision = current.revision;
    field.base = field.remote;
    field.remote = undefined;
    field.pending = null;
    if (choice === "theirs") {
      field.draft = field.base;
      field.status = "clean";
      field.reset = true;
      this._changed(nodeId, name);
      return;
    }
    field.status = "dirty";
    this.commit(nodeId, name);
  };

  EditCore.prototype.retry = function (nodeId, name) {
    const field = this.field(nodeId, name);
    if (field.status === "failed" || field.status === "offline") {
      field.status = "dirty";
      this.commit(nodeId, name);
    }
  };

  EditCore.prototype.retryAll = function () {
    this.tasks.forEach((task) => {
      task.fields.forEach((field) => {
        if (field.status === "offline") this.retry(task.nodeId, field.name);
      });
    });
    this.creates.forEach((draft) => {
      if (draft.status === "offline") this.submitCreate(draft);
    });
  };

  EditCore.prototype._pump = function (task) {
    if (task.inflight) return;
    while (task.queue.length) {
      const name = task.queue.shift();
      const field = this.field(task.nodeId, name);
      if (same(name, field.draft, field.base)) {
        field.status = "clean";
        this._changed(task.nodeId, name);
        continue;
      }
      const value = field.draft;
      const payload = {
        node_id: task.nodeId,
        expected_revision: task.revision,
        changes: { [name]: norm(name, value) },
      };
      // A lost response is retried with the SAME request id only when the
      // request is byte-identical; anything else is a new request.
      const key = JSON.stringify(payload);
      if (!field.pending || field.pending.key !== key) {
        field.pending = { key, requestId: newRequestId() };
      }
      payload.request_id = field.pending.requestId;
      field.sent = value;
      field.status = "saving";
      field.error = null;
      task.inflight = name;
      this._changed(task.nodeId, name);
      this._send(task, field, "edit", payload);
      return;
    }
  };

  EditCore.prototype._next = function (task) {
    this._pump(task);
    if (!task.inflight && task.waiters && task.waiters.length) task.waiters.shift()();
  };

  EditCore.prototype._send = function (task, field, operation, payload) {
    const settle = (outcome) => {
      task.inflight = null;
      this._settle(task, field, outcome);
      this._next(task);
    };
    Promise.resolve()
      .then(() => this.transport.send(operation, payload))
      .then((response) => settle({ response }), (error) => settle({ error }));
  };

  EditCore.prototype._settle = function (task, field, outcome) {
    const name = field.name;
    if (outcome.error || !outcome.response) {
      // Nothing is known to be saved. Keep the draft and the request id.
      field.status = this.isOnline() ? "failed" : "offline";
      if (outcome.error && outcome.error.name === "TypeError") field.status = "offline";
      field.error = "not_saved";
      this._changed(task.nodeId, name);
      return;
    }
    const { status, body } = outcome.response;
    if (status === 200 && body) {
      field.pending = null;
      field.base = field.sent;
      task.revision = body.revision;
      if (body.plan) {
        task.plan = body.plan;
        this.observeOthers(task, name, body.plan);
      }
      field.status = same(name, field.draft, field.sent) ? "saved" : "dirty";
      if (field.status === "dirty") task.queue.push(name);
      this._changed(task.nodeId, name);
      try { this.onSaved(task.nodeId, body); } catch (error) { /* display only */ }
      return;
    }
    field.pending = status >= 500 ? field.pending : null;
    if (status === 409 && body && body.code === "stale_revision") {
      const current = body.current || {};
      task.conflictPlan = current;
      field.status = "conflict";
      field.remote = current[name];
      field.error = null;
    } else if (status >= 500) {
      field.status = "failed";
      field.error = (body && body.code) || "server_error";
    } else {
      field.status = "failed";
      field.error = (body && body.code) || "refused";
    }
    this._changed(task.nodeId, name);
  };

  // After our own save, adopt the committed values of the task's OTHER
  // clean fields (another tab may have changed them), never a drafted one.
  EditCore.prototype.observeOthers = function (task, savedName, plan) {
    task.fields.forEach((field, name) => {
      if (name === savedName) return;
      if (field.status === "clean" || field.status === "saved") {
        if (!same(name, field.draft, plan[name])) {
          field.base = plan[name];
          field.draft = plan[name];
          this._changed(task.nodeId, name);
        }
      }
    });
  };

  // One create draft per "add" action: its request id is fixed for its
  // whole life, so resubmitting (Enter twice, a retry after a lost
  // response) can only ever name one task.
  EditCore.prototype.newCreate = function (projectKey, parent) {
    const draft = {
      key: newRequestId(), requestId: newRequestId(), projectKey,
      parent: parent || null, title: "", status: "dirty", error: null,
      nodeId: null, inflight: false,
    };
    this.creates.set(draft.key, draft);
    return draft;
  };

  EditCore.prototype.submitCreate = function (draft) {
    if (draft.inflight || draft.status === "saved") return Promise.resolve(draft);
    if (!norm("title", draft.title)) {
      draft.status = "failed";
      draft.error = "invalid_title";
      this._changed(null, "create");
      return Promise.resolve(draft);
    }
    draft.inflight = true;
    draft.status = "saving";
    draft.sentTitle = draft.title;
    this._changed(null, "create");
    const payload = {
      request_id: draft.requestId,
      project_key: draft.projectKey,
      title: norm("title", draft.title),
    };
    if (draft.parent) payload.parent = draft.parent;
    return Promise.resolve()
      .then(() => this.transport.send("create", payload))
      .then((response) => {
        draft.inflight = false;
        if (response.status === 200 && response.body) {
          draft.status = "saved";
          draft.nodeId = response.body.node_id;
          if (response.body.plan) this.observe(response.body.plan);
          try { this.onSaved(draft.nodeId, response.body); } catch (error) { /* noop */ }
        } else {
          draft.status = "failed";
          draft.error = (response.body && response.body.code) || "refused";
          if (response.status < 500) draft.requestId = newRequestId();
        }
        this._changed(null, "create");
        return draft;
      }, () => {
        draft.inflight = false;
        draft.status = "offline"; // request id kept: a retry replays
        draft.error = "not_saved";
        this._changed(null, "create");
        return draft;
      });
  };

  // Non-text operations (dependency, Linear link/unlink/create). Queued
  // behind the task's text saves so each presents the latest revision.
  EditCore.prototype.operate = function (nodeId, operation, extra) {
    const task = this.task(nodeId);
    task.notice = { status: "saving", operation };
    this._changed(nodeId, "operation");
    if (task.inflight) {
      // Wait behind the in-flight save so this presents its revision.
      task.waiters = task.waiters || [];
      return new Promise((resolve) => {
        task.waiters.push(() => resolve(this._operateNow(task, operation, extra)));
      });
    }
    return this._operateNow(task, operation, extra);
  };

  EditCore.prototype._operateNow = function (task, operation, extra) {
    const nodeId = task.nodeId;
    const payload = Object.assign(
      { request_id: newRequestId(), node_id: nodeId, expected_revision: task.revision },
      extra
    );
    task.inflight = "operation";
    return Promise.resolve()
      .then(() => this.transport.send(operation, payload))
      .then((response) => {
        if (response.status === 200 && response.body) {
          task.inflight = null;
          task.revision = response.body.revision;
          task.notice = { status: "saved", operation };
          if (response.body.plan) {
            task.plan = response.body.plan;
            this.observeOthers(task, null, response.body.plan);
          }
          try { this.onSaved(nodeId, response.body); } catch (error) { /* noop */ }
        } else {
          const code = (response.body && response.body.code) || "refused";
          task.notice = { status: code === "stale_revision" ? "conflict" : "failed", operation, error: code };
        }
        task.inflight = null;
        if (response.body && response.body.current) this.observe(response.body.current);
        this._changed(nodeId, "operation");
        this._next(task);
        return response;
      }, () => {
        task.inflight = null;
        task.notice = { status: "offline", operation, error: "not_saved" };
        this._changed(nodeId, "operation");
        this._next(task);
      });
  };

  // -- HTTP transport ---------------------------------------------------

  const ROUTES = {
    create: "/dashboard/api/tasks",
    edit: "/dashboard/api/tasks/edit",
    dependency: "/dashboard/api/tasks/dependency",
    link: "/dashboard/api/tasks/linear-link",
    unlink: "/dashboard/api/tasks/linear-unlink",
    create_issue: "/dashboard/api/tasks/linear-create",
    sync: "/dashboard/api/tasks/linear-sync",
  };

  // The x-csrf-token has ONE holder, console.js's (``hooks.csrf``: its
  // ``token()`` and ``refresh()``), which the project writes use too.
  function HttpTransport(config, csrf) {
    this.csrfHolder = csrf;
    this.timeoutMs = config.timeoutMs || 15000;
  }

  HttpTransport.prototype._post = function (url, payload) {
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    const timer = controller ? root.setTimeout(() => controller.abort(), this.timeoutMs) : null;
    return root.fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": this.csrfHolder.token() || "" },
      body: JSON.stringify(payload),
      signal: controller ? controller.signal : undefined,
    }).then((response) => response.json().catch(() => null).then((body) => ({ status: response.status, body })))
      .finally(() => { if (timer) root.clearTimeout(timer); });
  };

  HttpTransport.prototype.send = function (operation, payload) {
    const url = ROUTES[operation];
    return this._post(url, payload).then((result) => {
      // A daemon restart lapses the local session's CSRF token: fetch a
      // fresh one and resend the SAME request (same request id).
      if (result.status === 403 && result.body && result.body.code === "csrf_rejected") {
        return Promise.resolve(this.csrfHolder.refresh()).then(() => this._post(url, payload));
      }
      return result;
    });
  };

  // -- DOM binding --------------------------------------------------------

  const STATUS_TEXT = {
    clean: "",
    dirty: "Unsaved",
    queued: "Saving…",
    saving: "Saving…",
    saved: "Saved",
    failed: "Not saved",
    offline: "Not saved (offline)",
    conflict: "Changed elsewhere",
  };

  const LABELS = { title: "Title", scope: "Scope", acceptance: "Acceptance", milestone: "Milestone" };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function autoGrow(textarea) {
    textarea.style.height = "auto";
    textarea.style.height = textarea.scrollHeight + "px";
  }

  const Editor = {
    core: null,
    config: null,
    articles: new Map(),
    projects: {},
    relayout: () => {},
    refresh: () => {},

    init(config, hooks) {
      this.config = config;
      // One layout per frame at most, and only when an editor section
      // actually changed size (a growing textarea, a status line).
      const relayout = hooks.relayout || (() => {});
      let scheduled = false;
      this.relayout = () => {
        if (scheduled) return;
        scheduled = true;
        root.requestAnimationFrame(() => { scheduled = false; relayout(); });
      };
      this.resizeObserver = typeof ResizeObserver === "function"
        ? new ResizeObserver(() => this.relayout())
        : null;
      this.refresh = hooks.refresh || (() => {});
      this.transport = new HttpTransport(config, hooks.csrf);
      this.core = new EditCore({
        transport: this.transport,
        onChange: (nodeId, name) => this.render(nodeId, name),
        onSaved: (nodeId, body) => this.afterSave(nodeId, body),
      });
      root.addEventListener("online", () => this.core.retryAll());
    },

    afterSave(nodeId, body) {
      const linear = body && body.plan && body.plan.linear;
      const pending = linear && (
        ["validating", "creating"].indexOf(linear.link_state) !== -1 ||
        (linear.sync && ["pending", "retrying"].indexOf(linear.sync.status) !== -1)
      );
      if (pending && this.config.linear_sync) this.syncLinear(nodeId);
      this.refresh();
    },

    syncLinear(nodeId) {
      return this.transport.send("sync", { node_id: nodeId })
        .catch(() => null)
        .then(() => this.refresh());
    },

    // Called for every task article on every snapshot, after console.js
    // reconciled it. Builds the plan section once; afterwards only
    // re-renders values of fields without a draft.
    update(article, project, task) {
      this.projects[project.project_key] = project;
      const plan = task.plan;
      // INFRA-560: the page marks where the editor goes with
      // ``[data-editor-slot]``.
      const slot = article.querySelector("[data-editor-slot]");
      if (!slot) return;
      let section = slot.querySelector(".task-plan");
      if (!plan) {
        if (!section) {
          section = el("div", "task-plan task-plan--readonly");
          section.appendChild(el("p", "task-plan__notice",
            "Planned outside the dashboard (issue or packet); edit it in Linear."));
          slot.appendChild(section);
        }
        return;
      }
      // A re-rendered inspector gets the SAME editor section back, so a
      // draft being typed (and its status) survives the page's re-render.
      const known = this.articles.get(plan.node_id);
      if (!section && known && known.section.dataset.nodeId === plan.node_id) {
        section = known.section;
        slot.appendChild(section);
      }
      if (!section || section.dataset.nodeId !== plan.node_id) {
        if (section) section.remove();
        section = this.build(plan, project, task);
        slot.appendChild(section);
        this.articles.set(plan.node_id, { article, section, taskId: task.task_id, projectKey: project.project_key });
      }
      this.articles.get(plan.node_id).article = article;
      this.core.observe(plan);
      this.renderAll(plan.node_id);
    },

    build(plan, project, task) {
      const nodeId = plan.node_id;
      const section = el("div", "task-plan");
      section.dataset.nodeId = nodeId;
      const core = this.core;
      core.task(nodeId).plan = core.task(nodeId).plan || plan;
      // Autosave on a task bound to running work changes that work's
      // scope: say so before anyone types (the binding then needs renewal).
      const bound = el("p", "task-plan__bound");
      bound.setAttribute("role", "note");
      section.appendChild(bound);

      TEXT_FIELDS.forEach((name) => {
        const row = el("div", "task-field task-field--" + name);
        const label = el("label", "task-field__label", LABELS[name]);
        const multiline = name === "scope" || name === "acceptance";
        const input = multiline || name === "title" ? el("textarea", "task-field__input") : el("input", "task-field__input");
        if (input.tagName === "TEXTAREA") input.rows = 1;
        input.id = "plan-" + nodeId.replace(/[^A-Za-z0-9_-]/g, "_") + "-" + name;
        label.htmlFor = input.id;
        input.dataset.field = name;
        input.setAttribute("autocomplete", "off");
        input.setAttribute("spellcheck", name === "title" || multiline ? "true" : "false");
        input.addEventListener("input", () => {
          if (name === "title" && input.value.indexOf("\n") !== -1) input.value = input.value.replace(/\n/g, " ");
          if (input.tagName === "TEXTAREA") autoGrow(input);
          core.input(nodeId, name, input.value);
        });
        input.addEventListener("keydown", (event) => {
          if (event.key === "Enter" && !(event.shiftKey && multiline)) {
            event.preventDefault();
            core.commit(nodeId, name);
          } else if (event.key === "Escape") {
            event.preventDefault();
            core.escape(nodeId, name);
          }
        });
        input.addEventListener("blur", () => core.commit(nodeId, name));
        const status = el("span", "task-field__status");
        status.setAttribute("role", "status");
        status.setAttribute("aria-live", "polite");
        row.append(label, input, status);
        section.appendChild(row);
      });

      const selects = el("div", "task-field-row");
      const priority = this.selectField(nodeId, "priority", "Priority",
        [["", "None"], ["0", "0 (urgent)"], ["1", "1"], ["2", "2"], ["3", "3"], ["4", "4"]]);
      const parent = this.selectField(nodeId, "parent", "Parent", [["", "None"]]);
      selects.append(priority, parent);
      section.appendChild(selects);

      const deps = el("div", "task-deps");
      deps.appendChild(el("span", "task-field__label", "Depends on"));
      deps.appendChild(el("ul", "task-deps__list"));
      const add = el("select", "task-deps__add");
      add.setAttribute("aria-label", "Add prerequisite");
      add.addEventListener("change", () => {
        if (!add.value) return;
        const value = add.value;
        add.value = "";
        core.operate(nodeId, "dependency", { prerequisite: value, present: true });
      });
      deps.appendChild(add);
      section.appendChild(deps);

      const linear = el("div", "task-linear");
      linear.appendChild(el("span", "task-linear__state"));
      const controls = el("span", "task-linear__controls");
      linear.appendChild(controls);
      section.appendChild(linear);

      const notice = el("p", "task-plan__notice");
      notice.setAttribute("role", "status");
      section.appendChild(notice);

      const subtask = el("button", "task-plan__add", "Add subtask");
      subtask.type = "button";
      subtask.addEventListener("click", () => this.openCreate(section, project.project_key, nodeId));
      section.appendChild(subtask);
      if (this.resizeObserver) this.resizeObserver.observe(section);
      return section;
    },

    selectField(nodeId, name, labelText, options) {
      const wrap = el("label", "task-field task-field--" + name);
      wrap.appendChild(el("span", "task-field__label", labelText));
      const select = el("select", "task-field__input");
      select.dataset.field = name;
      options.forEach(([value, text]) => {
        const option = el("option", null, text);
        option.value = value;
        select.appendChild(option);
      });
      select.addEventListener("change", () => {
        const value = name === "priority" ? (select.value === "" ? null : Number(select.value))
          : (select.value || null);
        this.core.input(nodeId, name, value);
        this.core.commit(nodeId, name);
      });
      const status = el("span", "task-field__status");
      status.setAttribute("role", "status");
      wrap.append(select, status);
      return wrap;
    },

    openCreate(container, projectKey, parent) {
      if (container.querySelector(":scope > .task-create")) {
        container.querySelector(":scope > .task-create textarea").focus();
        return;
      }
      const draft = this.core.newCreate(projectKey, parent);
      const box = el("div", "task-create");
      const label = el("label", "task-field__label", parent ? "New subtask" : "New task");
      const input = el("textarea", "task-field__input");
      input.rows = 1;
      input.id = "create-" + draft.key;
      label.htmlFor = input.id;
      const status = el("span", "task-field__status");
      status.setAttribute("role", "status");
      box.append(label, input, status);
      container.appendChild(box);
      const show = () => {
        status.textContent = draft.status === "saved" ? "Created"
          : draft.status === "saving" ? "Creating…"
          : draft.status === "offline" ? "Not created (offline) -- Enter retries"
          : draft.status === "failed" ? "Not created: " + draft.error : "";
      };
      const submit = () => this.core.submitCreate(draft).then(() => {
        show();
        if (draft.status === "saved") {
          this.core.creates.delete(draft.key);
          box.remove();
          this.relayout();
        }
      });
      input.addEventListener("input", () => {
        input.value = input.value.replace(/\n/g, " ");
        draft.title = input.value;
      });
      input.addEventListener("keydown", (event) => {
        if (event.key === "Enter") { event.preventDefault(); submit(); show(); }
        else if (event.key === "Escape") {
          event.preventDefault();
          if (!draft.inflight) { this.core.creates.delete(draft.key); box.remove(); this.relayout(); }
        }
      });
      input.focus();
      this.relayout();
    },

    renderAll(nodeId) {
      FIELDS.forEach((name) => this.render(nodeId, name));
      this.render(nodeId, "operation");
    },

    render(nodeId, name) {
      if (nodeId === null) return;
      const entry = this.articles.get(nodeId);
      if (!entry) return;
      const { section } = entry;
      const task = this.core.task(nodeId);
      const plan = task.plan || {};
      if (name === "operation" || name === "parent" || name === "priority") {
        this.renderStructure(section, nodeId, plan, task);
      }
      if (FIELDS.indexOf(name) === -1) return;
      const field = this.core.field(nodeId, name);
      const input = section.querySelector('[data-field="' + name + '"]');
      if (!input) return;
      const redacted = (plan.redacted_fields || []).indexOf(name) !== -1;
      input.disabled = redacted;
      // Only a field WITHOUT a draft follows committed state; the element
      // being typed into is never rewritten by a refresh.
      if (field.status === "clean" || field.status === "saved" || redacted || field.reset) {
        field.reset = false;
        const value = field.draft === null || field.draft === undefined ? "" : String(field.draft);
        if (input.value !== value) {
          input.value = value;
          if (input.tagName === "TEXTAREA") autoGrow(input);
        }
      }
      input.classList.toggle("task-field__input--dirty", field.status !== "clean" && field.status !== "saved");
      const status = input.parentElement.querySelector(".task-field__status");
      status.textContent = "";
      if (redacted) {
        status.textContent = "Hidden: contains a restricted term";
        return;
      }
      let text = STATUS_TEXT[field.status] || "";
      if (field.status === "failed" && field.error && field.error !== "not_saved") text += ": " + field.error;
      if (text) status.appendChild(document.createTextNode(text));
      if (field.status === "failed" || field.status === "offline") {
        status.appendChild(this.button("Retry", () => this.core.retry(nodeId, name)));
      }
      if (field.status === "conflict") {
        const theirs = field.remote === null || field.remote === undefined ? "(empty)" : String(field.remote);
        status.appendChild(document.createTextNode(": “" + theirs + "” "));
        status.appendChild(this.button("Keep mine", () => this.core.resolve(nodeId, name, "mine")));
        status.appendChild(this.button("Use theirs", () => this.core.resolve(nodeId, name, "theirs")));
      }
      entry.status = status;
    },

    button(text, onClick) {
      const button = el("button", "task-inline-button", text);
      button.type = "button";
      button.addEventListener("mousedown", (event) => event.preventDefault());
      button.addEventListener("click", onClick);
      return button;
    },

    renderStructure(section, nodeId, plan, task) {
      const entry = this.articles.get(nodeId);
      const project = this.projects[entry.projectKey] || { tasks: [] };
      const titleOf = (id) => {
        const match = project.tasks.find((t) => t.task_id === id || (t.aliases || []).indexOf(id) !== -1);
        return match ? match.title : id;
      };
      const selfIds = new Set([nodeId, entry.taskId]);
      // Parent options: every other task of the project.
      const parentSelect = section.querySelector('[data-field="parent"]');
      const parentField = this.core.field(nodeId, "parent");
      const candidates = project.tasks.filter((t) => !selfIds.has(t.task_id));
      const optionIds = (t) => (t.plan ? t.plan.node_id : t.task_id);
      const wanted = [["", "None"]].concat(candidates.map((t) => [optionIds(t), t.title]));
      if (parentSelect.options.length !== wanted.length ||
          wanted.some(([v, t], i) => parentSelect.options[i].value !== v || parentSelect.options[i].text !== t)) {
        parentSelect.textContent = "";
        wanted.forEach(([value, text]) => {
          const option = el("option", null, text);
          option.value = value;
          parentSelect.appendChild(option);
        });
      }
      if (parentField.status === "clean" || parentField.status === "saved") {
        parentSelect.value = parentField.draft || "";
      }
      const prioritySelect = section.querySelector('[data-field="priority"]');
      const priorityField = this.core.field(nodeId, "priority");
      if (priorityField.status === "clean" || priorityField.status === "saved") {
        prioritySelect.value = priorityField.draft === null || priorityField.draft === undefined ? "" : String(priorityField.draft);
      }
      // Prerequisites.
      const list = section.querySelector(".task-deps__list");
      const depsKey = stableKey([plan.prerequisites || [], project.tasks.map((t) => [t.task_id, t.title])]);
      const depsChanged = list.dataset.key !== depsKey;
      if (depsChanged) list.dataset.key = depsKey;
      if (depsChanged) list.textContent = "";
      if (depsChanged) (plan.prerequisites || []).forEach((id) => {
        const li = el("li", null, titleOf(id) + " ");
        li.appendChild(this.button("Remove", () =>
          this.core.operate(nodeId, "dependency", { prerequisite: id, present: false })));
        list.appendChild(li);
      });
      if (depsChanged && !(plan.prerequisites || []).length) list.appendChild(el("li", "muted", "None"));
      const add = section.querySelector(".task-deps__add");
      const addWanted = [["", "Add prerequisite…"]].concat(
        candidates
          .filter((t) => (plan.prerequisites || []).indexOf(optionIds(t)) === -1)
          .map((t) => [optionIds(t), t.title])
      );
      if (add.options.length !== addWanted.length ||
          addWanted.some(([v, t], i) => add.options[i].value !== v || add.options[i].text !== t)) {
        add.textContent = "";
        addWanted.forEach(([value, text]) => {
          const option = el("option", null, text);
          option.value = value;
          add.appendChild(option);
        });
      }
      this.renderBound(section, plan);
      this.renderLinear(section, nodeId, plan);
      // Task-level operation notice.
      const notice = section.querySelector(".task-plan__notice");
      const n = task.notice;
      notice.textContent = !n ? ""
        : n.status === "saving" ? "Saving…"
        : n.status === "saved" ? "Saved"
        : n.status === "offline" ? "Not saved (offline)"
        : n.status === "conflict" ? "Changed elsewhere; showing the current plan -- try again"
        : "Not saved: " + n.error;
    },

    renderBound(section, plan) {
      const bound = section.querySelector(".task-plan__bound");
      const text = plan.bound_execution
        ? "Bound to running work (" + plan.bound_execution + "). Saving scope or " +
          "acceptance marks its binding for explicit renewal."
        : "";
      bound.hidden = !text;
      if (bound.textContent !== text) bound.textContent = text;
    },

    renderLinear(section, nodeId, plan) {
      const linear = plan.linear || {};
      const state = section.querySelector(".task-linear__state");
      const controls = section.querySelector(".task-linear__controls");
      // Rebuilt only when the Linear facts changed, so a refresh never
      // wipes an issue id being typed into the link field.
      const key = stableKey([linear, !!this.config.linear_sync]);
      if (controls.dataset.key === key) return;
      controls.dataset.key = key;
      controls.textContent = "";
      const parts = [];
      const describe = (effect) => {
        if (!effect) return null;
        if (effect.status === "retrying") return "retrying (" + effect.attempts + " attempts, " + effect.error + ")";
        if (effect.status === "failed") return "failed: " + effect.error;
        return effect.status;
      };
      if (linear.local_only) {
        parts.push("Local only -- not in Linear");
        const input = el("input", "task-linear__link");
        input.placeholder = "ISSUE-123";
        input.setAttribute("aria-label", "Link Linear issue");
        controls.appendChild(input);
        controls.appendChild(this.button("Link", () => {
          const value = input.value.trim().toUpperCase();
          if (value) this.core.operate(nodeId, "link", { issue_id: value });
        }));
        controls.appendChild(this.button("Create in Linear", () => this.core.operate(nodeId, "create_issue", {})));
      } else if (linear.link_state === "creating") {
        parts.push("Linear issue creation " + describe(linear.create));
      } else {
        const link = {
          linked: "Linked to " + linear.issue_id,
          validating: "Linked to " + linear.issue_id + " -- validation pending",
          valid: "Linked to " + linear.issue_id + " (validated)",
          invalid: "Link to " + linear.issue_id + " failed validation: " + (linear.link && linear.link.error),
        }[linear.link_state] || ("Linked to " + linear.issue_id);
        parts.push(link);
        if (linear.sync) parts.push("Linear sync r" + linear.sync.revision + ": " + describe(linear.sync));
        controls.appendChild(this.button("Unlink", () => this.core.operate(nodeId, "unlink", {})));
      }
      if (linear.create && linear.create.status === "failed") {
        controls.appendChild(this.button("Retry create", () => this.core.operate(nodeId, "create_issue", {})));
      }
      const pending = ["validating", "creating"].indexOf(linear.link_state) !== -1 ||
        (linear.sync && ["pending", "retrying"].indexOf(linear.sync.status) !== -1);
      if (pending && this.config.linear_sync) {
        controls.appendChild(this.button("Retry sync", () => this.syncLinear(nodeId)));
      }
      state.textContent = parts.join(" · ");
    },

    projectHeader(section, projectKey) {
      if (section.querySelector(".task-plan__add--project")) return;
      const outline = section.querySelector(".dashboard-outline");
      if (!outline) return;
      const button = el("button", "task-plan__add task-plan__add--project", "Add task");
      button.type = "button";
      const holder = el("div", "task-plan__project-create");
      button.addEventListener("click", () => this.openCreate(holder, projectKey, null));
      outline.parentNode.insertBefore(button, outline);
      outline.parentNode.insertBefore(holder, outline);
    },
  };

  root.HermesTaskEditor = { EditCore, HttpTransport, Editor, IDLE_MS, newRequestId };
})(window);
