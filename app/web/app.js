(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const attr = (v) => esc(v);
  const enc = encodeURIComponent;
  const state = {
    token: localStorage.getItem("patchdeck_token") || sessionStorage.getItem("patchdeck_token") || "",
    dashboard: null,
    profiles: [],
    sources: [],
    settings: null,
    jobs: [],
    currentJob: null,
    patches: null,
  };

  function toast(message, kind = "") {
    const el = $("#toast");
    el.textContent = message;
    el.className = "toast " + kind;
    el.hidden = false;
    clearTimeout(el._timer);
    el._timer = setTimeout(() => (el.hidden = true), 5200);
  }

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {});
    if (state.token) headers["Authorization"] = "Bearer " + state.token;
    if (options.body && !(options.body instanceof Blob) && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.body);
    }
    const res = await fetch(path, Object.assign({}, options, { headers }));
    if (res.status === 401) {
      showLogin();
      throw new Error("Unauthorized");
    }
    let payload = null;
    const type = res.headers.get("Content-Type") || "";
    if (type.includes("application/json")) payload = await res.json();
    if (!res.ok) {
      const message = payload && payload.error ? payload.error.message : `${res.status} ${res.statusText}`;
      const error = new Error(message);
      error.payload = payload;
      throw error;
    }
    return payload;
  }

  function showLogin() {
    const dialog = $("#login-dialog");
    if (!dialog.open) dialog.showModal();
  }

  $("#login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const token = $("#login-token").value.trim();
    if (!token) return;
    const remember = $("#login-remember").checked;
    state.token = token;
    try {
      await api("/api/me");
      if (remember) {
        localStorage.setItem("patchdeck_token", token);
        sessionStorage.removeItem("patchdeck_token");
      } else {
        sessionStorage.setItem("patchdeck_token", token);
        localStorage.removeItem("patchdeck_token");
      }
      $("#login-dialog").close();
      $("#login-token").value = "";
      boot();
    } catch (err) {
      state.token = "";
      toast("Login failed: " + err.message, "error");
    }
  });

  $("#logout").addEventListener("click", () => {
    state.token = "";
    localStorage.removeItem("patchdeck_token");
    sessionStorage.removeItem("patchdeck_token");
    showLogin();
  });

  $("#theme-toggle").addEventListener("click", () => {
    const root = document.documentElement;
    const current = root.getAttribute("data-theme");
    const next = current === "dark" ? "light" : "dark";
    root.setAttribute("data-theme", next);
    localStorage.setItem("patchdeck_theme", next);
  });

  const savedTheme = localStorage.getItem("patchdeck_theme");
  if (savedTheme) document.documentElement.setAttribute("data-theme", savedTheme);

  function fmtDate(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return esc(value);
    return date.toLocaleString(undefined, { year: "numeric", month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  }
  function fmtSize(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return n + " B";
    const units = ["KB", "MB", "GB"];
    let value = n / 1024;
    let index = 0;
    while (value >= 1024 && index < units.length - 1) { value /= 1024; index += 1; }
    return value.toFixed(1) + " " + units[index];
  }
  function badge(status) {
    const value = String(status || "unknown").toLowerCase();
    const kind = ["success", "ok", "sent"].includes(value) ? "ok"
      : ["failed", "error", "bad"].includes(value) ? "bad"
      : ["running", "queued", "pending"].includes(value) ? "running"
      : ["skipped"].includes(value) ? "skipped" : "";
    return `<span class="badge ${kind}">${esc(value)}</span>`;
  }
  function emptyBox(message) { return `<div class="empty">${esc(message)}</div>`; }
  function formValue(form, name) {
    const el = form.elements.namedItem(name);
    return el ? el.value : "";
  }
  function checked(form, name) {
    const el = form.elements.namedItem(name);
    return !!(el && el.checked);
  }
  function jsonPretty(value) {
    if (value === null || value === undefined) return "";
    try { return JSON.stringify(value, null, 2); } catch { return String(value); }
  }

  async function loadSources() {
    const data = await api("/api/sources");
    state.sources = data.sources || [];
    return state.sources;
  }
  async function loadSettings() {
    const data = await api("/api/settings");
    state.settings = data.settings || {};
    return state.settings;
  }
  async function loadProfiles() {
    const data = await api("/api/profiles");
    state.profiles = data.profiles || [];
    return state.profiles;
  }
  async function loadDashboard() {
    state.dashboard = await api("/api/dashboard");
    state.profiles = state.dashboard.profiles || [];
    return state.dashboard;
  }

  function nav(view) {
    $$(".nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === view));
  }

  async function route() {
    const hash = location.hash.replace(/^#\/?/, "") || "dashboard";
    const parts = hash.split("/").filter(Boolean);
    const view = parts[0] || "dashboard";
    nav(view);
    try {
      if (view === "dashboard") await renderDashboard();
      else if (view === "apps") await renderApps(parts[1], parts[2]);
      else if (view === "sources") await renderSources();
      else if (view === "history") await renderHistory();
      else if (view === "settings") await renderSettings();
      else location.hash = "#/dashboard";
    } catch (err) {
      if (err.message !== "Unauthorized") {
        $("#view").innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
      }
    }
  }

  async function renderDashboard() {
    await loadDashboard();
    const d = state.dashboard;
    const stats = d.jobs || { counts: {}, queued: 0 };
    const running = stats.running ? `<div class="warn-box">Job #${stats.running.id} is running: ${esc(stats.running.progress || stats.running.kind)}</div>` : "";
    const cards = (d.profiles || []).map(profileCard).join("");
    $("#view").innerHTML = `
      <div class="page-head">
        <div class="grow">
          <h1>Dashboard</h1>
          <p class="muted">Patched Android apps, compatible versions and the next scheduled run.</p>
        </div>
        <div class="actions">
          <button data-action="check-all">Check all</button>
          <button data-action="build-all">Build all</button>
          <button class="primary" data-action="add-app">+ Add app</button>
        </div>
      </div>
      ${running}
      <div class="summary-strip">
        <div class="stat"><span class="muted small">Profiles</span><b>${(d.profiles || []).length}</b></div>
        <div class="stat"><span class="muted small">Queued</span><b>${stats.queued || 0}</b></div>
        <div class="stat"><span class="muted small">Running</span><b>${stats.running ? 1 : 0}</b></div>
        <div class="stat"><span class="muted small">Sources</span><b>${(d.sources || []).length}</b></div>
      </div>
      ${cards ? `<div class="grid cards">${cards}</div>` : emptyBox("No app profiles yet. Add YouTube, YouTube Music, Reddit or any app supported by a patch source.")}
      <div class="panel" style="margin-top:1rem">
        <div class="page-head" style="margin:0 0 .6rem"><div class="grow"><h2>Recent jobs</h2></div><button class="small" data-action="refresh">Refresh</button></div>
        ${recentJobs(d.recent_jobs || [])}
      </div>`;
  }

  function profileCard(profile) {
    const last = profile.last_artifact;
    const job = profile.last_job;
    const update = profile.update_available ? `<span class="badge warn">update available</span>` : `<span class="badge ok">up to date</span>`;
    return `<article class="card ${profile.enabled ? "" : "disabled"}">
      <div class="card-head">
        <div class="grow">
          <h3>${esc(profile.name)}</h3>
          <div class="subtle mono">${esc(profile.package)}</div>
        </div>
        ${profile.enabled ? `<span class="badge">enabled</span>` : `<span class="badge">disabled</span>`}
      </div>
      <div class="summary-strip" style="margin:.5rem 0 .2rem">${update}${profile.conflicts && profile.conflicts.length ? `<span class="badge bad">conflict</span>` : ""}${profile.missing_patches && profile.missing_patches.length ? `<span class="badge bad">missing patches</span>` : ""}</div>
      <dl class="kv">
        <dt>Installed build</dt><dd>${last ? esc(last.app_version) : "—"}</dd>
        <dt>Latest compatible</dt><dd>${esc(profile.latest_supported || "—")}</dd>
        <dt>Last build</dt><dd>${fmtDate(profile.last_build_at)}</dd>
        <dt>Next run</dt><dd>${profile.schedule === "manual" || profile.schedule === "disabled" ? esc(profile.schedule) : fmtDate(profile.next_run_at)}</dd>
        <dt>Patches</dt><dd>${profile.patch_count || 0} · ${esc(profile.arch)}</dd>
        <dt>Last job</dt><dd>${job ? `${badge(job.status)} <span class="subtle">#${job.id} ${esc(job.kind)}</span>` : "—"}</dd>
      </dl>
      ${job && job.error ? `<div class="error-box">${esc(job.error)}</div>` : ""}
      <div class="card-actions">
        <button data-action="check" data-id="${profile.id}" class="small">Check</button>
        <button data-action="build" data-id="${profile.id}" class="small">Build</button>
        <button data-action="force-build" data-id="${profile.id}" class="small" title="Ignore the fingerprint and build again">Force</button>
        <a class="btn small" href="#/apps/${profile.id}">Open</a>
      </div>
    </article>`;
  }

  function recentJobs(jobs) {
    if (!jobs.length) return emptyBox("No jobs yet.");
    return `<div class="table-wrap"><table class="grid-table">
      <thead><tr><th>ID</th><th>Profile</th><th>Kind</th><th>Status</th><th>Version</th><th>When</th><th></th></tr></thead>
      <tbody>${jobs.map((job) => `<tr>
        <td>#${job.id}</td>
        <td>${esc(profileName(job.profile_id))}</td>
        <td>${esc(job.kind)}</td>
        <td>${badge(job.status)}</td>
        <td>${esc(job.app_version || "—")}</td>
        <td class="nowrap">${fmtDate(job.created_at)}</td>
        <td><button class="small" data-action="view-job" data-id="${job.id}">Log</button></td>
      </tr>`).join("")}</tbody></table></div>`;
  }

  function profileName(id) {
    const profile = (state.profiles || []).find((p) => p.id === id);
    return profile ? profile.name : (id ? `#${id}` : "—");
  }

  async function renderApps(id, tab) {
    if (!id) {
      await Promise.all([loadProfiles(), loadSources()]);
      const rows = state.profiles.map((profile) => `<tr>
        <td><a href="#/apps/${profile.id}">${esc(profile.name)}</a><div class="subtle mono">${esc(profile.package)}</div></td>
        <td>${profile.enabled ? `<span class="badge ok">enabled</span>` : `<span class="badge">disabled</span>`}</td>
        <td>${esc(profile.latest_supported || "—")}</td>
        <td>${esc(profile.last_app_version || "—")}</td>
        <td>${profile.patch_count || 0}</td>
        <td class="nowrap">${profile.schedule === "manual" || profile.schedule === "disabled" ? esc(profile.schedule) : fmtDate(profile.next_run_at)}</td>
        <td><a class="btn small" href="#/apps/${profile.id}">Open</a></td>
      </tr>`).join("");
      $("#view").innerHTML = `<div class="page-head"><div class="grow"><h1>Apps</h1><p class="muted">Each profile keeps its own source, patches, architecture, schedule and delivery settings.</p></div><div class="actions"><button class="primary" data-action="add-app">+ Add app</button></div></div>
        ${rows ? `<div class="table-wrap"><table class="grid-table"><thead><tr><th>App</th><th>Status</th><th>Latest compatible</th><th>Last build</th><th>Patches</th><th>Next run</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>` : emptyBox("No profiles yet.")}`;
      return;
    }
    if (id === "new") {
      await loadSources();
      renderAppCreate();
      return;
    }
    await Promise.all([loadSources(), loadSettings()]);
    const data = await api(`/api/profiles/${enc(id)}`);
    const profile = data.profile;
    const activeTab = tab || "general";
    $("#view").innerHTML = `
      <div class="page-head">
        <div class="grow"><h1>${esc(profile.name)}</h1><div class="subtle mono">${esc(profile.package)}</div></div>
        <div class="actions">
          <button data-action="check" data-id="${profile.id}">Check</button>
          <button data-action="build" data-id="${profile.id}" class="primary">Build</button>
          <button data-action="force-build" data-id="${profile.id}">Force</button>
          <button data-action="delete-profile" data-id="${profile.id}" class="danger">Delete</button>
        </div>
      </div>
      <div class="summary-strip">
        <div class="stat"><span class="muted small">Latest compatible</span><b>${esc(profile.latest_supported || "—")}</b></div>
        <div class="stat"><span class="muted small">Last build</span><b>${esc(profile.last_app_version || "—")}</b></div>
        <div class="stat"><span class="muted small">Patches</span><b>${profile.patch_count || 0}</b></div>
        <div class="stat"><span class="muted small">Next run</span><b>${profile.schedule === "manual" || profile.schedule === "disabled" ? esc(profile.schedule) : fmtDate(profile.next_run_at)}</b></div>
      </div>
      ${(profile.warnings || []).map((w) => `<div class="warn-box">${esc(w)}</div>`).join("")}
      ${(profile.missing_patches || []).length ? `<div class="error-box">Missing patches: ${esc(profile.missing_patches.join(", "))}</div>` : ""}
      ${(profile.conflicts || []).length ? `<div class="error-box">${esc(profile.conflicts.join("; "))}</div>` : ""}
      <div class="tabs">
        ${tabButton(profile.id, "general", "General", activeTab)}
        ${tabButton(profile.id, "patches", "Patches", activeTab)}
        ${tabButton(profile.id, "delivery", "Telegram", activeTab)}
        ${tabButton(profile.id, "artifacts", "Artifacts", activeTab)}
      </div>
      <div id="tab-content"></div>`;
    if (activeTab === "patches") await renderPatchesTab(profile);
    else if (activeTab === "delivery") renderDeliveryTab(profile);
    else if (activeTab === "artifacts") await renderArtifactsTab(profile);
    else renderGeneralTab(profile);
  }

  function tabButton(id, tab, label, active) {
    return `<button data-action="profile-tab" data-id="${id}" data-tab="${tab}" class="${tab === active ? "active" : ""}">${esc(label)}</button>`;
  }

  function sourceChecks(selected) {
    const selectedIds = new Set(selected || []);
    if (!state.sources.length) return `<div class="help">No sources yet. Add one from the Sources page.</div>`;
    return state.sources.map((source) => `<label class="check"><input type="checkbox" name="source_ids" value="${source.id}" ${selectedIds.has(source.id) ? "checked" : ""}> ${esc(source.name)} <span class="subtle">${esc(source.bundle_version ? "v" + source.bundle_version : "not fetched")}</span></label>`).join("");
  }

  function scheduleFields(profile) {
    const schedule = profile.schedule || "monthly";
    return `<label>Schedule
      <select name="schedule">
        ${["manual", "daily", "weekly", "monthly", "cron", "disabled"].map((value) => `<option value="${value}" ${schedule === value ? "selected" : ""}>${value}</option>`).join("")}
      </select>
    </label>
    <label>Time (local, HH:MM)<input name="schedule_time" value="${attr(profile.schedule_time || "04:00")}" pattern="[0-9]{1,2}:[0-9]{2}"></label>
    <label class="span-2">Cron expression (only when schedule = cron)<input name="schedule_cron" value="${attr(profile.schedule_cron || "")}" placeholder="0 4 1 * *"></label>`;
  }

  function renderAppCreate() {
    $("#view").innerHTML = `
      <div class="page-head"><div class="grow"><h1>Add app</h1><p class="muted">The package name must be supported by at least one patch source.</p></div><a class="btn" href="#/apps">Back</a></div>
      <form class="panel" data-form="profile-create">
        <div class="form-grid">
          <label>Display name<input name="name" required placeholder="YouTube"></label>
          <label>Package name<input name="package" required placeholder="com.google.android.youtube"></label>
          <label class="span-2">Patch sources (none = all enabled sources)<div>${sourceChecks([])}</div></label>
          <label>Channel<select name="channel"><option value="stable">stable</option><option value="prerelease">prerelease</option></select></label>
          <label>Architecture<select name="arch">${["arm64-v8a", "armeabi-v7a", "x86_64", "x86", "auto", "universal"].map((a) => `<option>${a}</option>`).join("")}</select></label>
          <label>Patch mode<select name="patch_mode"><option value="default">default</option><option value="custom">custom</option></select></label>
          <label>Pinned app version (optional)<input name="pinned_version" placeholder="e.g. 21.30.216"></label>
          ${scheduleFields({ schedule: "monthly", schedule_time: "04:00" })}
          <label class="check span-2"><input type="checkbox" name="enabled" checked> Enabled</label>
        </div>
        <div class="form-actions"><button class="primary" type="submit">Create profile</button></div>
      </form>`;
  }

  function renderGeneralTab(profile) {
    $("#tab-content").innerHTML = `
      <form class="panel" data-form="profile-general" data-id="${profile.id}">
        <div class="form-grid">
          <label>Display name<input name="name" value="${attr(profile.name)}" required></label>
          <label>Package name<input name="package" value="${attr(profile.package)}" required></label>
          <label>Channel<select name="channel">${["stable", "prerelease"].map((v) => `<option ${profile.channel === v ? "selected" : ""}>${v}</option>`).join("")}</select></label>
          <label>Architecture<select name="arch">${["arm64-v8a", "armeabi-v7a", "x86_64", "x86", "auto", "universal", "arm64-v8a,armeabi-v7a"].map((v) => `<option ${profile.arch === v ? "selected" : ""}>${v}</option>`).join("")}</select></label>
          <label>Pinned app version (optional)<input name="pinned_version" value="${attr(profile.pinned_version || "")}" placeholder="newest compatible"></label>
          <label>Provider order<input name="provider_order" value="${attr(profile.provider_order || "")}" placeholder="archive_org,apkpure"></label>
          <label class="span-2">Manual APK URL (fallback; skips download discovery)<input name="manual_apk_url" value="${attr(profile.manual_apk_url || "")}" placeholder="https://…/app.apk"></label>
          <label class="span-2">Patch sources (none = all enabled sources)<div>${sourceChecks(profile.source_ids)}</div></label>
          ${scheduleFields(profile)}
          <label>Retention count<input type="number" name="retention_count" min="1" max="50" value="${attr(profile.retention_count || 3)}"></label>
          <label>Retention days<input type="number" name="retention_days" min="0" max="3650" value="${attr(profile.retention_days || 180)}"></label>
          <label class="check"><input type="checkbox" name="enabled" ${profile.enabled ? "checked" : ""}> Enabled</label>
          <label class="check"><input type="checkbox" name="allow_experimental" ${profile.allow_experimental ? "checked" : ""}> Allow experimental app targets</label>
        </div>
        <div class="form-actions"><button class="primary" type="submit">Save profile</button><button type="button" data-action="check" data-id="${profile.id}">Check updates</button></div>
      </form>
      <div class="panel">
        <h2>Manual build</h2>
        <p class="muted small">Upload an authorized APK/APKM/XAPK when discovery cannot find the right file. The uploaded version must be supported by the selected patches.</p>
        <input type="file" id="manual-upload" accept=".apk,.apkm,.xapk,.apks">
        <div class="form-actions"><button type="button" data-action="upload-build" data-id="${profile.id}">Upload and build</button></div>
      </div>`;
  }

  async function renderPatchesTab(profile) {
    $("#tab-content").innerHTML = `<div class="panel">Loading patch metadata…</div>`;
    let data;
    try {
      data = await api(`/api/profiles/${profile.id}/patches`);
    } catch (err) {
      $("#tab-content").innerHTML = `<div class="error-box">${esc(err.message)}</div>`;
      return;
    }
    const patches = data.patches || [];
    const selected = patches.filter((p) => p.selected).length;
    const warning = (data.warnings || []).map((w) => `<div class="warn-box">${esc(w)}</div>`).join("");
    const needs = data.needs_refresh ? `<div class="warn-box">One or more sources have no cached metadata. Refresh them from the Sources page first.</div>` : "";
    $("#tab-content").innerHTML = `
      <form class="panel" data-form="profile-patches" data-id="${profile.id}">
        <div class="page-head" style="margin-top:0">
          <div class="grow"><h2>Patch selection</h2><p class="muted">${esc(selected)} selected · ${patches.length} available in this profile's sources.</p></div>
          <label class="inline"><input type="radio" name="patch_mode" value="default" ${data.mode !== "custom" ? "checked" : ""}> Default</label>
          <label class="inline"><input type="radio" name="patch_mode" value="custom" ${data.mode === "custom" ? "checked" : ""}> Custom</label>
        </div>
        ${warning}${needs}
        <div class="actions" style="margin:.5rem 0">
          <button type="button" class="small" data-action="patch-select-all">Select defaults</button>
          <button type="button" class="small" data-action="patch-clear">Clear</button>
          <input id="patch-search" placeholder="Filter patches…" style="max-width:260px">
        </div>
        <div class="patch-list" id="patch-list">
          ${patches.map(patchRow).join("")}
        </div>
        <p class="help">Default mode uses the upstream recommended patches. Custom mode stores every selected patch and its options; new upstream patches follow their default state. The options JSON is sent to the Morphe CLI.</p>
        <div class="form-actions"><button class="primary" type="submit">Save patch selection</button></div>
      </form>`;
  }

  function patchRow(patch) {
    const options = (patch.options || []).map((option) => optionRow(patch, option)).join("");
    const targets = (patch.targets || []).filter((t) => !t.experimental).slice(0, 3).map((t) => t.version).join(", ");
    return `<div class="patch-row" data-patch-search="${attr((patch.name + " " + patch.description).toLowerCase())}">
      <input type="checkbox" data-patch-key="${attr(patch.key)}" ${patch.selected ? "checked" : ""} aria-label="Enable ${attr(patch.name)}">
      <div class="patch-main">
        <div class="patch-name">${esc(patch.name)} <span class="badge">${esc(patch.source_name)}</span> ${patch.scope === "universal" ? `<span class="badge">universal</span>` : ""}</div>
        <div class="patch-desc">${esc(patch.description)}</div>
        <div class="patch-meta">index ${patch.index}${targets ? " · stable targets: " + esc(targets) : ""}${patch.default ? " · enabled by default" : ""}</div>
        ${options ? `<div class="patch-options">${options}</div>` : ""}
      </div>
    </div>`;
  }

  function optionRow(patch, option) {
    const key = `${patch.key}::${option.key}`;
    const value = patch.options_values ? patch.options_values[option.key] : option.default;
    let input;
    if (option.values && typeof option.values === "object") {
      const entries = Object.entries(option.values);
      input = `<select data-option-key="${attr(key)}" data-option-type="string">${entries.map(([label, val]) => {
        const encoded = val === null ? "__null__" : String(val);
        const selected = value === val || String(value) === String(val) ? "selected" : "";
        return `<option value="${attr(encoded)}" ${selected}>${esc(label)}</option>`;
      }).join("")}</select>`;
    } else if (String(option.type || "").toLowerCase().includes("boolean")) {
      input = `<label class="check"><input type="checkbox" data-option-key="${attr(key)}" data-option-type="boolean" ${value ? "checked" : ""}> enabled</label>`;
    } else {
      input = `<input type="text" data-option-key="${attr(key)}" data-option-type="string" value="${attr(value ?? "")}" placeholder="${attr(option.default ?? "")}">`;
    }
    return `<div class="option-row"><label>${esc(option.title || option.key)}${option.required ? " *" : ""}</label>${input}${option.description ? `<div class="help">${esc(option.description).slice(0, 700)}</div>` : ""}</div>`;
  }

  function renderDeliveryTab(profile) {
    const items = profile.telegram_json && profile.telegram_json.length ? profile.telegram_json : [];
    $("#tab-content").innerHTML = `
      <form class="panel" data-form="profile-delivery" data-id="${profile.id}">
        <h2>Telegram destinations</h2>
        <p class="muted">Empty list = use the global Telegram destination from Settings. Add one row to override it for this profile.</p>
        <div id="destination-rows" class="list">
          ${items.map((item, index) => destinationRow(item, index)).join("")}
        </div>
        <div class="form-actions"><button type="button" data-action="add-destination">+ Add destination</button><button class="primary" type="submit">Save destinations</button></div>
      </form>
      <div class="panel"><h2>Delivery notes</h2><p class="muted small">The cloud Telegram Bot API accepts documents up to 50 MB. Larger APKs need a self-hosted Bot API server and <code>telegram_api_base</code> in Settings. Failed deliveries can be retried from History without rebuilding.</p></div>`;
  }

  function destinationRow(item, index) {
    return `<div class="list-row destination-row">
      <div class="grow"><label>Chat ID<input data-dest="chat_id" value="${attr(item.chat_id || "")}" placeholder="-100… or @channel"></label></div>
      <div class="grow"><label>Topic ID (optional)<input data-dest="message_thread_id" value="${attr(item.message_thread_id || "")}"></label></div>
      <div class="grow"><label>Label (optional)<input data-dest="label" value="${attr(item.label || "")}"></label></div>
      <button type="button" class="danger small" data-action="remove-destination" data-index="${index}">Remove</button>
    </div>`;
  }

  async function renderArtifactsTab(profile) {
    const data = await api(`/api/profiles/${profile.id}/artifacts`);
    const rows = (data.artifacts || []).map((artifact) => `<tr>
      <td><div>${esc(artifact.filename)}</div><div class="subtle mono">${esc(artifact.sha256).slice(0, 24)}…</div></td>
      <td>${esc(artifact.app_version || "—")}</td>
      <td>${esc(artifact.arch || "—")}</td>
      <td>${fmtSize(artifact.size)}</td>
      <td class="nowrap">${fmtDate(artifact.created_at)}</td>
      <td><button class="small" data-action="download-artifact" data-id="${artifact.id}" data-name="${attr(artifact.filename)}">Download</button>
          <button class="small danger" data-action="delete-artifact" data-id="${artifact.id}">Delete</button></td>
    </tr>`).join("");
    $("#tab-content").innerHTML = `<div class="panel"><h2>Build artifacts</h2>${rows ? `<div class="table-wrap"><table class="grid-table"><thead><tr><th>File</th><th>Version</th><th>Arch</th><th>Size</th><th>Built</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>` : emptyBox("No artifacts yet.")}</div>`;
  }

  async function renderSources() {
    await loadSources();
    const rows = state.sources.map((source) => `<tr>
      <td><div><b>${esc(source.name)}</b> ${source.trusted ? `<span class="badge ok">trusted</span>` : `<span class="badge bad">untrusted</span>`} ${source.enabled ? "" : `<span class="badge">disabled</span>`}</div>
        <div class="subtle mono">${esc(source.kind)} · ${esc(source.url)}</div>
        ${source.last_error ? `<div class="error-box">${esc(source.last_error)}</div>` : ""}</td>
      <td>${source.bundle_version ? `<div>v${esc(source.bundle_version)}</div><div class="subtle">${esc(source.bundle_name || "")}</div>` : `<span class="muted">not fetched</span>`}</td>
      <td>${source.package_count || 0} apps<br><span class="subtle">${source.patch_count || 0} patches</span></td>
      <td>${source.patcher_version ? esc(source.patcher_version) : "—"}</td>
      <td class="nowrap">${fmtDate(source.fetched_at)}</td>
      <td class="nowrap">
        <button class="small" data-action="refresh-source" data-id="${source.id}">Refresh</button>
        <button class="small" data-action="toggle-source" data-id="${source.id}" data-field="trusted" data-value="${source.trusted ? 0 : 1}">${source.trusted ? "Untrust" : "Trust"}</button>
        <button class="small" data-action="toggle-source" data-id="${source.id}" data-field="enabled" data-value="${source.enabled ? 0 : 1}">${source.enabled ? "Disable" : "Enable"}</button>
        <button class="small danger" data-action="delete-source" data-id="${source.id}">Delete</button>
      </td>
    </tr>`).join("");
    $("#view").innerHTML = `
      <div class="page-head"><div class="grow"><h1>Sources</h1><p class="muted">Patch bundles are executable upstream code. Only trust sources you have reviewed.</p></div></div>
      <div class="panel">
        <h2>Add source</h2>
        <form data-form="source-add">
          <div class="form-grid">
            <label>Name<input name="name" placeholder="Morphe Patches"></label>
            <label>Kind<select name="kind"><option value="github">GitHub repository</option><option value="gitlab">GitLab repository</option><option value="metadata">Metadata JSON URL</option></select></label>
            <label class="span-2">URL / repository<input name="url" required placeholder="MorpheApp/morphe-patches or https://example.com/patches-bundle.json"></label>
            <label>Channel<select name="channel"><option value="stable">stable</option><option value="prerelease">prerelease</option></select></label>
            <label>Pinned bundle version<input name="pinned_version" placeholder="optional, e.g. 2.4.0"></label>
            <label class="check span-2"><input type="checkbox" name="trusted"> I trust this source and will execute its patches</label>
          </div>
          <div class="form-actions"><button class="primary" type="submit">Add and refresh</button></div>
        </form>
      </div>
      <div class="panel">
        <h2>Local bundle</h2>
        <p class="muted small">Upload an .mpp/.rvp built by you or downloaded from a trusted source. Local bundles are marked trusted because you supplied them explicitly.</p>
        <input type="file" id="source-upload" accept=".mpp,.rvp">
        <div class="form-actions"><button type="button" data-action="upload-source">Upload bundle</button></div>
      </div>
      <div class="panel">
        <h2>Configured sources</h2>
        ${rows ? `<div class="table-wrap"><table class="grid-table"><thead><tr><th>Source</th><th>Bundle</th><th>Apps / patches</th><th>Patcher</th><th>Fetched</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>` : emptyBox("No sources configured.")}
      </div>`;
  }

  async function renderHistory() {
    const status = sessionStorage.getItem("patchdeck_job_status") || "";
    await loadProfiles();
    const data = await api(`/api/jobs?limit=100${status ? "&status=" + enc(status) : ""}`);
    state.jobs = data.jobs || [];
    const rows = state.jobs.map((job) => `<tr>
      <td>#${job.id}</td>
      <td>${esc(profileName(job.profile_id))}</td>
      <td>${esc(job.kind)}</td>
      <td>${badge(job.status)}</td>
      <td>${esc(job.trigger || "")}</td>
      <td>${esc(job.app_version || "—")}</td>
      <td class="nowrap">${fmtDate(job.created_at)}</td>
      <td><button class="small" data-action="view-job" data-id="${job.id}">Details</button></td>
    </tr>`).join("");
    $("#view").innerHTML = `
      <div class="page-head"><div class="grow"><h1>Build history</h1><p class="muted">Jobs run one at a time to bound memory use. Failed builds never replace the last good artifact.</p></div>
        <div class="actions"><select id="job-status-filter" style="width:auto"><option value="">all statuses</option>${["queued", "running", "success", "skipped", "failed"].map((s) => `<option ${status === s ? "selected" : ""}>${s}</option>`).join("")}</select><button data-action="refresh">Refresh</button></div></div>
      <div class="panel">${rows ? `<div class="table-wrap"><table class="grid-table"><thead><tr><th>ID</th><th>Profile</th><th>Kind</th><th>Status</th><th>Trigger</th><th>Version</th><th>Created</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>` : emptyBox("No jobs match.")}</div>`;
  }

  async function renderSettings() {
    const settings = await loadSettings();
    $("#view").innerHTML = `
      <div class="page-head"><div class="grow"><h1>Settings</h1><p class="muted">Global defaults. Per-profile values override Telegram and retention settings.</p></div></div>
      <form class="panel" data-form="settings">
        <h2>Telegram</h2>
        <div class="form-grid">
          <label class="check"><input type="checkbox" name="telegram_enabled" ${settings.telegram_enabled === "1" ? "checked" : ""}> Enabled</label>
          <label>Bot token ${settings.telegram_token_set ? `<span class="badge ok">configured</span>` : `<span class="badge warn">missing</span>`}<input type="password" name="telegram_token" placeholder="${settings.telegram_token_set ? "leave blank to keep the current token" : "123456:ABC…"}" autocomplete="off"></label>
          <label>Default chat ID<input name="telegram_chat_id" value="${attr(settings.telegram_chat_id || "")}" placeholder="-100… or @channel"></label>
          <label>Forum topic ID<input name="telegram_topic_id" value="${attr(settings.telegram_topic_id || "")}"></label>
          <label class="span-2">Bot API base<input name="telegram_api_base" value="${attr(settings.telegram_api_base || "https://api.telegram.org")}" placeholder="https://api.telegram.org"><span class="help">Point this to your self-hosted Bot API server to exceed the 50 MB cloud limit.</span></label>
        </div>
        <div class="form-actions"><button class="primary" type="submit">Save settings</button><button type="button" data-action="test-telegram">Send test message</button></div>
      </form>
      <form class="panel" data-form="settings">
        <h2>Providers and resources</h2>
        <div class="form-grid">
          <label>Provider order<input name="providers" value="${attr(settings.providers || "archive_org,apkpure")}"></label>
          <label>Source refresh (hours)<input type="number" name="source_refresh_hours" min="1" max="720" value="${attr(settings.source_refresh_hours || 12)}"></label>
          <label>Max download (MB)<input type="number" name="max_download_mb" min="1" max="4096" value="${attr(settings.max_download_mb || 500)}"></label>
          <label>Build timeout (seconds)<input type="number" name="build_timeout_seconds" min="60" max="21600" value="${attr(settings.build_timeout_seconds || 3600)}"></label>
          <label>Default retention count<input type="number" name="retention_count" min="1" max="50" value="${attr(settings.retention_count || 3)}"></label>
          <label>Default retention days<input type="number" name="retention_days" min="0" max="3650" value="${attr(settings.retention_days || 180)}"></label>
          <label>Default timezone<input name="timezone" value="${attr(settings.timezone || "Europe/Rome")}"></label>
          <label>Java options (restart required)<input name="java_opts" value="${attr(settings.java_opts || "")}" placeholder="-Xmx4g"></label>
          <label class="check span-2"><input type="checkbox" name="allow_private_urls" ${settings.allow_private_urls === "1" ? "checked" : ""}> Allow private/loopback URLs for manually configured sources</label>
        </div>
        <div class="form-actions"><button class="primary" type="submit">Save settings</button></div>
      </form>
      <div class="panel">
        <h2>Signing identity</h2>
        <dl class="kv">
          <dt>Keystore</dt><dd>${settings.keystore_ready ? `<span class="badge ok">ready</span>` : `<span class="badge bad">missing</span>`}</dd>
          <dt>Certificate SHA-256</dt><dd class="mono">${esc(settings.keystore_sha256 || "—")}</dd>
          <dt>CLI version</dt><dd>${esc(settings.cli_version || "—")}</dd>
          <dt>Data directory</dt><dd class="mono">${esc(settings.data_dir || "")}</dd>
        </dl>
        <p class="muted small">Back up <code>keystore.jks</code> and <code>keystore.pass</code> together. Restoring the same pair preserves install-over-update compatibility.</p>
      </div>
      <div class="panel">
        <h2>API token</h2>
        <p class="muted small">Rotating invalidates the current browser session and any Hermes skill configuration using the old token.</p>
        <div class="form-actions"><button class="danger" data-action="rotate-token">Rotate API token</button></div>
      </div>`;
  }

  // -- actions ---------------------------------------------------------
  async function jobAction(kind, id, force = false) {
    try {
      const body = kind === "build" ? { force } : {};
      const data = await api(`/api/profiles/${id}/${kind}`, { method: "POST", body });
      toast(`Job #${data.job_id} queued`, "ok");
      if (location.hash.startsWith("#/dashboard")) await renderDashboard();
      else if (location.hash.startsWith("#/history")) await renderHistory();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function openJob(id) {
    const data = await api(`/api/jobs/${id}`);
    const job = data.job;
    $("#modal-title").textContent = `Job #${job.id} · ${job.kind}`;
    const logData = await api(`/api/jobs/${id}/log`);
    $("#modal-body").innerHTML = `
      <div class="summary-strip">${badge(job.status)}<span class="badge">${esc(job.trigger || "")}</span>${job.app_version ? `<span class="badge">v${esc(job.app_version)}</span>` : ""}</div>
      ${job.error ? `<div class="error-box">${esc(job.error)}</div>` : ""}
      <div class="actions" style="margin:.6rem 0">
        ${job.artifact ? `<button class="small" data-action="download-artifact" data-id="${job.artifact.id}" data-name="${attr(job.artifact.filename)}">Download APK</button>` : ""}
        ${job.artifact ? `<button class="small" data-action="retry-delivery" data-id="${job.id}">Retry Telegram delivery</button>` : ""}
        ${job.profile_id ? `<button class="small" data-action="force-build" data-id="${job.profile_id}">Force rebuild</button>` : ""}
      </div>
      ${job.result ? `<details><summary class="subtle">Result JSON</summary><pre class="log-box">${esc(jsonPretty(job.result))}</pre></details>` : ""}
      <h3 style="margin-top:.8rem">Log (last 500 lines)</h3>
      <pre class="log-box" id="job-log">${esc(logData.log || "(empty)")}</pre>`;
    $("#modal").showModal();
  }

  async function downloadArtifact(id, name) {
    try {
      const res = await fetch(`/api/artifacts/${id}/download`, { headers: { Authorization: "Bearer " + state.token } });
      if (!res.ok) throw new Error(`Download failed (${res.status})`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = name || "patched.apk";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 30000);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function uploadAndBuild(profileId) {
    const input = $("#manual-upload");
    if (!input || !input.files.length) return toast("Choose an APK file first", "error");
    const file = input.files[0];
    try {
      toast("Uploading " + file.name + "…");
      const res = await fetch("/api/uploads", {
        method: "POST",
        headers: { Authorization: "Bearer " + state.token, "Content-Type": "application/octet-stream", "X-Filename": file.name },
        body: file,
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error ? data.error.message : "Upload failed");
      await jobActionWithBody(profileId, { upload_id: data.upload_id, force: true });
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function jobActionWithBody(id, body) {
    const data = await api(`/api/profiles/${id}/build`, { method: "POST", body });
    toast(`Build job #${data.job_id} queued`, "ok");
  }

  function collectDestinations() {
    return $$(".destination-row").map((row) => {
      const item = {};
      row.querySelectorAll("[data-dest]").forEach((input) => {
        const value = input.value.trim();
        if (value) item[input.dataset.dest] = value;
      });
      return item;
    }).filter((item) => item.chat_id);
  }

  function collectPatchSelection() {
    const patches = {};
    $$("[data-patch-key]").forEach((checkbox) => {
      const key = checkbox.dataset.patchKey;
      const options = {};
      $$("[data-option-key]").forEach((input) => {
        if (!input.dataset.optionKey.startsWith(key + "::")) return;
        const optionKey = input.dataset.optionKey.slice(key.length + 2);
        if (input.type === "checkbox") options[optionKey] = !!input.checked;
        else if (input.value === "__null__") options[optionKey] = null;
        else if (input.dataset.optionType === "number") options[optionKey] = Number(input.value);
        else options[optionKey] = input.value;
      });
      if (checkbox.checked) patches[key] = { enabled: true, options };
      else patches[key] = { enabled: false, options };
    });
    return { version: 1, patches };
  }

  document.addEventListener("submit", async (event) => {
    const form = event.target.closest("form[data-form]");
    if (!form) return;
    event.preventDefault();
    const kind = form.dataset.form;
    try {
      if (kind === "profile-create") {
        const sourceIds = $$("input[name=source_ids]:checked", form).map((el) => Number(el.value));
        const body = {
          name: formValue(form, "name"), package: formValue(form, "package"), source_ids: sourceIds,
          channel: formValue(form, "channel"), arch: formValue(form, "arch"), patch_mode: formValue(form, "patch_mode"),
          pinned_version: formValue(form, "pinned_version"), schedule: formValue(form, "schedule"),
          schedule_time: formValue(form, "schedule_time"), schedule_cron: formValue(form, "schedule_cron"),
          enabled: checked(form, "enabled"),
        };
        const data = await api("/api/profiles", { method: "POST", body });
        toast("Profile created", "ok");
        location.hash = `#/apps/${data.profile.id}`;
      } else if (kind === "profile-general") {
        const sourceIds = $$("input[name=source_ids]:checked", form).map((el) => Number(el.value));
        const body = {
          name: formValue(form, "name"), package: formValue(form, "package"), source_ids: sourceIds,
          channel: formValue(form, "channel"), arch: formValue(form, "arch"),
          pinned_version: formValue(form, "pinned_version"), provider_order: formValue(form, "provider_order"),
          manual_apk_url: formValue(form, "manual_apk_url"), schedule: formValue(form, "schedule"),
          schedule_time: formValue(form, "schedule_time"), schedule_cron: formValue(form, "schedule_cron"),
          enabled: checked(form, "enabled"), allow_experimental: checked(form, "allow_experimental"),
          retention_count: Number(formValue(form, "retention_count")), retention_days: Number(formValue(form, "retention_days")),
        };
        await api(`/api/profiles/${form.dataset.id}`, { method: "PATCH", body });
        toast("Profile saved", "ok");
        await route();
      } else if (kind === "profile-patches") {
        const mode = (form.querySelector("input[name=patch_mode]:checked") || {}).value || "default";
        const body = { patch_mode: mode };
        if (mode === "custom") body.patch_selection = collectPatchSelection();
        await api(`/api/profiles/${form.dataset.id}`, { method: "PATCH", body });
        toast("Patch selection saved", "ok");
        await route();
      } else if (kind === "profile-delivery") {
        await api(`/api/profiles/${form.dataset.id}`, { method: "PATCH", body: { telegram_json: collectDestinations() } });
        toast("Destinations saved", "ok");
        await route();
      } else if (kind === "source-add") {
        const body = {
          name: formValue(form, "name"), kind: formValue(form, "kind"), url: formValue(form, "url"),
          channel: formValue(form, "channel"), pinned_version: formValue(form, "pinned_version"),
          trusted: checked(form, "trusted"),
        };
        toast("Source added; refresh queued…", "ok");
        const data = await api("/api/sources", { method: "POST", body });
        if (data.job_id) toast(`Refresh job #${data.job_id} queued`, "ok");
        setTimeout(renderSources, 2500);
      } else if (kind === "settings") {
        const body = {};
        Array.from(form.elements).forEach((input) => {
          if (!input.name) return;
          if (input.type === "checkbox") body[input.name] = input.checked;
          else if (input.value !== "") body[input.name] = input.value;
        });
        await api("/api/settings", { method: "PATCH", body });
        toast("Settings saved", "ok");
        await renderSettings();
      }
    } catch (err) {
      toast(err.message, "error");
    }
  });

  document.addEventListener("change", (event) => {
    if (event.target.id === "job-status-filter") {
      sessionStorage.setItem("patchdeck_job_status", event.target.value);
      renderHistory();
    }
  });

  document.addEventListener("input", (event) => {
    if (event.target.id === "patch-search") {
      const query = event.target.value.toLowerCase();
      $$("[data-patch-search]").forEach((row) => {
        row.style.display = row.dataset.patchSearch.includes(query) ? "" : "none";
      });
    }
  });

  document.addEventListener("click", async (event) => {
    const target = event.target.closest("[data-action]");
    if (!target) return;
    const action = target.dataset.action;
    const id = Number(target.dataset.id || 0);
    try {
      if (action === "refresh") await route();
      else if (action === "add-app") location.hash = "#/apps/new";
      else if (action === "profile-tab") {
        const profileId = target.dataset.id;
        location.hash = `#/apps/${profileId}/${target.dataset.tab}`;
      } else if (action === "check") await jobAction("check", id);
      else if (action === "build") await jobAction("build", id, false);
      else if (action === "force-build") await jobAction("build", id, true);
      else if (action === "check-all") {
        const data = await api("/api/actions/check-all", { method: "POST", body: {} });
        toast(`${data.jobs.length} check job(s) queued`, "ok");
        setTimeout(renderDashboard, 1200);
      } else if (action === "build-all") {
        const data = await api("/api/actions/build-all", { method: "POST", body: {} });
        toast(`${data.jobs.length} build job(s) queued`, "ok");
        setTimeout(renderDashboard, 1200);
      } else if (action === "view-job") await openJob(id);
      else if (action === "close-modal") $("#modal").close();
      else if (action === "download-artifact") await downloadArtifact(id, target.dataset.name);
      else if (action === "retry-delivery") {
        const data = await api(`/api/jobs/${id}/retry-delivery`, { method: "POST", body: {} });
        toast(`Delivery job #${data.job_id} queued`, "ok");
      } else if (action === "delete-profile") {
        if (!confirm("Delete this profile? Artifacts stay on disk only if they are not cascaded.")) return;
        await api(`/api/profiles/${id}`, { method: "DELETE" });
        toast("Profile deleted", "ok");
        location.hash = "#/apps";
      } else if (action === "delete-artifact") {
        if (!confirm("Delete this artifact file?")) return;
        await api(`/api/artifacts/${id}`, { method: "DELETE" });
        await route();
      } else if (action === "refresh-source") {
        const data = await api(`/api/sources/${id}/refresh`, { method: "POST", body: {} });
        toast(`Refresh job #${data.job_id} queued`, "ok");
        setTimeout(renderSources, 2500);
      } else if (action === "toggle-source") {
        const body = {};
        body[target.dataset.field] = target.dataset.value === "1";
        await api(`/api/sources/${id}`, { method: "PATCH", body });
        await renderSources();
      } else if (action === "delete-source") {
        if (!confirm("Delete this patch source?")) return;
        await api(`/api/sources/${id}`, { method: "DELETE" });
        await renderSources();
      } else if (action === "upload-source") {
        const input = $("#source-upload");
        if (!input.files.length) return toast("Choose an .mpp/.rvp file", "error");
        const file = input.files[0];
        const res = await fetch("/api/sources/upload", {
          method: "POST",
          headers: { Authorization: "Bearer " + state.token, "Content-Type": "application/octet-stream", "X-Filename": file.name, "X-Source-Name": file.name },
          body: file,
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error ? data.error.message : "Upload failed");
        toast(data.job_id ? `Local source refresh job #${data.job_id} queued` : "Local source added", "ok");
        setTimeout(renderSources, 1500);
      } else if (action === "upload-build") await uploadAndBuild(Number(target.dataset.id));
      else if (action === "patch-select-all") {
        $$("[data-patch-key]").forEach((checkbox) => { checkbox.checked = !!checkbox.closest(".patch-row").querySelector(".patch-meta")?.textContent.includes("enabled by default"); });
      } else if (action === "patch-clear") {
        $$("[data-patch-key]").forEach((checkbox) => { checkbox.checked = false; });
      } else if (action === "add-destination") {
        const container = $("#destination-rows");
        const index = container.children.length;
        container.insertAdjacentHTML("beforeend", destinationRow({}, index));
      } else if (action === "remove-destination") {
        target.closest(".destination-row").remove();
      } else if (action === "test-telegram") {
        const data = await api("/api/settings/telegram/test", { method: "POST", body: {} });
        toast(`Test message sent (id ${data.result.message_id || "?"})`, "ok");
      } else if (action === "rotate-token") {
        if (!confirm("Rotate the API token? The current browser session will stop working.")) return;
        const data = await api("/api/settings/token", { method: "POST", body: {} });
        await navigator.clipboard?.writeText(data.token).catch(() => {});
        alert("New API token (also copied if the browser allowed it):\n\n" + data.token + "\n\nUpdate the Hermes skill and log in again.");
        state.token = "";
        localStorage.removeItem("patchdeck_token");
        sessionStorage.removeItem("patchdeck_token");
        showLogin();
      }
    } catch (err) {
      if (err.message !== "Unauthorized") toast(err.message, "error");
    }
  });

  $("#modal").addEventListener("click", (event) => {
    if (event.target === $("#modal")) $("#modal").close();
  });

  async function boot() {
    try {
      await loadSettings();
      await route();
    } catch (err) {
      if (err.message === "Unauthorized") return;
      toast(err.message, "error");
    }
  }

  window.addEventListener("hashchange", () => route());
  if (!state.token) showLogin();
  else boot();
})();
