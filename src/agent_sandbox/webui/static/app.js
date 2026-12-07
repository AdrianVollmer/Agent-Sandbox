// The control desk. A classic (non-module) script at the end of <body>, so the
// first render from the embedded data happens before the first paint.
"use strict";

(() => {
  const POLL_DETAIL_MS = 2000;
  const POLL_SESSIONS_MS = 5000;

  const $ = (id) => document.getElementById(id);
  const boot = JSON.parse($("bootstrap").textContent);

  const state = {
    sessions: boot.sessions,
    detail: boot.selected,
    selectedId: boot.selected ? boot.selected.session.id : null,
    // Hosts seen blocked so far per session, to tell new denials apart
    seenBlocked: new Map(),
    shell: null,
  };

  // ---------- small helpers ----------

  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
      if (key === "class") node.className = value;
      else if (key === "dataset") Object.assign(node.dataset, value);
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else if (value !== undefined && value !== null) node.setAttribute(key, value);
    }
    node.append(...children.filter((c) => c !== null && c !== undefined));
    return node;
  }

  /** Make `list` hold one child per item, reusing children by key so nothing flickers. */
  function reconcile(list, items, key, create, update) {
    const existing = new Map([...list.children].map((child) => [child.dataset.key, child]));
    let previous = null;
    for (const item of items) {
      const k = key(item);
      let node = existing.get(k);
      if (node) existing.delete(k);
      else node = create(item);
      node.dataset.key = k;
      update(node, item);
      const expected = previous ? previous.nextSibling : list.firstChild;
      if (node !== expected) list.insertBefore(node, expected);
      previous = node;
    }
    for (const stale of existing.values()) stale.remove();
  }

  const timeFormat = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  const dayFormat = new Intl.DateTimeFormat(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit" });

  function since(iso) {
    const date = new Date(iso);
    const sameDay = date.toDateString() === new Date().toDateString();
    return sameDay ? `since ${timeFormat.format(date).slice(0, 5)}` : `since ${dayFormat.format(date)}`;
  }

  function shortPath(path) {
    const parts = path.split("/").filter(Boolean);
    return parts.length <= 2 ? path : `…/${parts.slice(-2).join("/")}`;
  }

  function plural(n, one, many) {
    return `${n} ${n === 1 ? one : many}`;
  }

  /** The wildcard covering a host's parent domain, e.g. .github.com for api.github.com. */
  function parentWildcard(host) {
    if (/^[\d.]+$/.test(host) || host.includes(":")) return null;
    const labels = host.split(".");
    return labels.length >= 3 ? `.${labels.slice(1).join(".")}` : null;
  }

  let statusTimer = null;
  function say(message, tone = "info") {
    const status = $("status");
    status.textContent = message;
    status.dataset.tone = tone;
    status.dataset.visible = "true";
    clearTimeout(statusTimer);
    statusTimer = setTimeout(() => (status.dataset.visible = "false"), tone === "error" ? 8000 : 3500);
  }

  async function api(path, options = {}) {
    const response = await fetch(path, {
      headers: options.body ? { "Content-Type": "application/json" } : {},
      ...options,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(data.error || `${response.status} ${response.statusText}`);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function setLive(ok) {
    $("live").dataset.state = ok ? "ok" : "stale";
    $("live").querySelector(".live-text").textContent = ok ? "Live" : "Reconnecting…";
  }

  // ---------- rendering ----------

  function renderSessions() {
    const list = $("session-list");
    $("no-sessions").hidden = state.sessions.length > 0;
    reconcile(
      list,
      state.sessions,
      (s) => s.id,
      (s) => {
        const link = el("a", { class: "session-link", href: `/s/${s.id}` });
        link.addEventListener("click", (event) => {
          if (event.metaKey || event.ctrlKey || event.shiftKey || event.button !== 0) return;
          event.preventDefault();
          select(s.id, { push: true });
        });
        return el("li", {}, link);
      },
      (node, s) => {
        const link = node.firstChild;
        link.title = s.cwd;
        link.replaceChildren(
          el("span", { class: "plate" }, s.id),
          el("span", { class: "session-cwd" }, shortPath(s.cwd)),
          el("span", { class: "session-meta" }, `${since(s.started)}, ${plural(s.allowed.length, "exception", "exceptions")}`),
        );
        if (s.id === state.selectedId) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
      },
    );
  }

  // The same host can be blocked on several ports
  function denialKey(denial) {
    return `${denial.host} ${denial.port}`;
  }

  function blockedRow(denial) {
    const allow = el("button", { class: "btn btn-go", type: "button" }, "Allow");
    allow.addEventListener("click", () => change("allow", [denial.destination], allow));
    const actions = el("div", { class: "row-actions" }, allow);
    const parent = parentWildcard(denial.host);
    if (parent) {
      // The server adds the port when it is not one every destination gets
      const ported = denial.destination === `${denial.host}:${denial.port}`;
      const wildcard = ported ? `${parent}:${denial.port}` : parent;
      const where = ported ? ` on port ${denial.port}` : "";
      const wide = el(
        "button",
        { class: "btn btn-quiet", type: "button", title: `Allow ${parent.slice(1)} and all its subdomains${where}` },
        wildcard,
      );
      wide.addEventListener("click", () => change("allow", [wildcard], wide));
      actions.append(wide);
    }
    return el("li", { class: "row" }, el("div", { class: "row-host" }), actions, el("div", { class: "row-meta" }));
  }

  function updateBlockedRow(node, denial) {
    const port = denial.port && denial.port !== 443 ? el("span", { class: "row-port" }, `:${denial.port}`) : null;
    node.querySelector(".row-host").replaceChildren(denial.host, ...(port ? [port] : []));
    const last = timeFormat.format(new Date(denial.last_seen));
    node.querySelector(".row-meta").textContent = `${plural(denial.count, "attempt", "attempts")}, last at ${last}`;
  }

  function allowedRow(entry) {
    const revoke = el("button", { class: "btn btn-quiet btn-revoke", type: "button" }, "Revoke");
    revoke.addEventListener("click", () => change("revoke", [entry], revoke));
    return el("li", { class: "row" }, el("div", { class: "row-host" }, entry), el("div", { class: "row-actions" }, revoke));
  }

  function renderDetail() {
    const detail = state.detail;
    $("desk").hidden = !detail;
    $("idle").hidden = Boolean(detail) || state.sessions.length === 0;
    if (!detail) return;
    const { session, blocked } = detail;
    document.title = `agent-sandbox: ${session.id}`;

    // Rows that were not there on the previous render get a brief highlight
    const seen = state.seenBlocked.get(session.id);
    const fresh = seen ? blocked.filter((d) => !seen.has(denialKey(d))) : [];
    state.seenBlocked.set(session.id, new Set(blocked.map(denialKey)));

    $("mimic-cwd").textContent = shortPath(session.cwd);
    $("mimic-cwd").title = session.cwd;
    $("mimic-blocked").textContent = blocked.length ? `holding ${plural(blocked.length, "destination", "destinations")}` : "all clear";
    $("mimic-allowed").textContent = `config + ${plural(session.allowed.length, "exception", "exceptions")}`;
    const signal = $("signal");
    if (fresh.length) {
      signal.dataset.state = "alert";
      signal.addEventListener("animationend", () => (signal.dataset.state = "held"), { once: true });
    } else if (signal.dataset.state !== "alert") {
      signal.dataset.state = blocked.length ? "held" : "clear";
    }

    $("blocked-count").textContent = blocked.length || "";
    $("allow-all").hidden = blocked.length < 2;
    $("blocked-empty").hidden = blocked.length > 0 || Boolean(detail.blocked_error);
    $("blocked-error").hidden = !detail.blocked_error;
    $("blocked-error").textContent = detail.blocked_error ? `Cannot read the proxy's log: ${detail.blocked_error}` : "";
    const freshKeys = new Set(fresh.map(denialKey));
    reconcile($("blocked-list"), blocked, denialKey, blockedRow, (node, d) => {
      updateBlockedRow(node, d);
      if (freshKeys.has(denialKey(d))) {
        node.classList.remove("row-new");
        void node.offsetWidth; // restart the animation
        node.classList.add("row-new");
      }
    });

    $("allowed-count").textContent = session.allowed.length || "";
    $("allowed-empty").hidden = session.allowed.length > 0;
    reconcile($("allowed-list"), session.allowed, (e) => e, allowedRow, () => {});
  }

  // ---------- data ----------

  async function refreshDetail() {
    const id = state.selectedId;
    if (!id) return;
    try {
      const detail = await api(`/api/sessions/${encodeURIComponent(id)}`);
      if (id !== state.selectedId) return; // the user moved on meanwhile
      state.detail = detail;
      setLive(true);
      renderDetail();
    } catch (error) {
      if (error.status === 404) {
        state.detail = null;
        state.selectedId = null;
        await refreshSessions();
        say(`Session ${id} has ended.`);
      } else {
        setLive(false);
      }
    }
  }

  async function refreshSessions() {
    try {
      state.sessions = (await api("/api/sessions")).sessions;
      setLive(true);
    } catch {
      setLive(false);
      return;
    }
    if (!state.selectedId && state.sessions.length === 1) {
      await select(state.sessions[0].id, { push: false });
      return;
    }
    renderSessions();
    renderDetail();
  }

  async function select(id, { push }) {
    if (id === state.selectedId) return;
    closeShell();
    state.selectedId = id;
    if (push) history.pushState({ id }, "", `/s/${id}`);
    renderSessions();
    await refreshDetail();
  }

  async function change(action, destinations, button) {
    if (!state.selectedId) return false;
    if (button) button.disabled = true;
    try {
      const result = await api(`/api/sessions/${encodeURIComponent(state.selectedId)}/${action}`, {
        method: "POST",
        body: JSON.stringify(Array.isArray(destinations) ? { destinations } : destinations),
      });
      const verb = action === "allow" ? "Allowed" : "Revoked";
      if (result.reload_error) {
        say(`${verb} ${result.changed.join(", ")}, but the proxy did not reload: ${result.reload_error}`, "error");
      } else if (result.changed.length) {
        say(`${verb} ${result.changed.join(", ")}`);
      } else {
        say(action === "allow" ? "Already allowed" : "Nothing to revoke");
      }
      await Promise.all([refreshDetail(), refreshSessions()]);
      return true;
    } catch (error) {
      say(error.message, "error");
      return false;
    } finally {
      if (button && button.isConnected) button.disabled = false;
    }
  }

  // Poll while the tab is visible; refresh right away when it comes back
  function every(ms, fn) {
    let timer = null;
    const tick = async () => {
      await fn();
      timer = document.hidden ? null : setTimeout(tick, ms);
    };
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && timer === null) tick();
    });
    timer = setTimeout(tick, ms);
  }

  // ---------- shell ----------

  function shellService() {
    return document.querySelector('input[name="service"]:checked').value;
  }

  async function openShell() {
    const id = state.selectedId;
    if (!id || state.shell) return;
    const drawer = $("drawer");
    const service = shellService();
    drawer.dataset.open = "true";
    $("shell-toggle").textContent = "Close shell";
    $("shell-status").textContent = `Connecting to ${service} in ${id}…`;
    const { openTerminal } = await import("/static/terminal.js");
    state.shell = openTerminal($("terminal"), {
      url: `/api/sessions/${encodeURIComponent(id)}/shell?service=${service}`,
      onOpen: () => ($("shell-status").textContent = `${service} in ${id}`),
      onExit: (message) => {
        $("shell-status").textContent = message;
        $("shell-toggle").textContent = "Open shell";
        state.shell = null;
      },
    });
  }

  function closeShell() {
    if (state.shell) state.shell.close();
    state.shell = null;
    $("drawer").dataset.open = "false";
    $("shell-toggle").textContent = "Open shell";
    $("shell-status").textContent = "";
    $("terminal").replaceChildren();
  }

  // ---------- wiring ----------

  $("allow-all").addEventListener("click", (event) => change("allow", { all: true }, event.currentTarget));

  $("add-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = $("add-input");
    const destinations = input.value.split(/[\s,]+/).filter(Boolean);
    if (!destinations.length) return;
    if (await change("allow", destinations, event.submitter)) input.value = "";
  });

  $("shell-toggle").addEventListener("click", () => {
    if (state.shell || $("drawer").dataset.open === "true") closeShell();
    else openShell();
  });

  window.addEventListener("popstate", () => {
    const match = location.pathname.match(/^\/s\/([^/]+)$/);
    if (match) select(decodeURIComponent(match[1]), { push: false });
  });

  renderSessions();
  renderDetail();
  every(POLL_DETAIL_MS, refreshDetail);
  every(POLL_SESSIONS_MS, refreshSessions);
})();
