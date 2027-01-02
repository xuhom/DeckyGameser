import { locale, translate } from "./i18n.js";

let language = locale(navigator.language);
let languageOverride = false;
const t = (key, values) => translate(language, key, values);

const $ = (id) => document.getElementById(id);
const storageKey = "deckygameser.token";
const statuses = new Map(Object.entries({
  queued: ["pause", "stop"],
  downloading: ["pause", "stop"],
  extracting: ["pause", "stop"],
  pausing: [],
  paused: ["resume", "stop"],
  stopping: [],
  stopped: ["delete"],
  failed: ["resume", "stop", "delete"],
  awaiting_entry: ["select_entry", "stop", "delete"],
  awaiting_steam: ["retry_steam", "delete"],
  configuring: [],
  installed: ["refresh_artwork", "delete"],
  updated: ["delete"],
  deleting: [],
}));
const providerByHost = new Map([
  ["pan.baidu.com", "baidu"], ["pan.quark.cn", "quark"], ["115.com", "115"],
  ["115cdn.com", "115"], ["anxia.com", "115"],
]);
const rows = new Map();
const pending = new Map();
let token = "";
let session = 0;
let refreshVersion = 0;
let loadingJobs = false;
let lastUpdate = null;
let lastCount = 0;
let deleteTarget = null;
let pollTimer;
let settings = null;
let settingsBusy = false;
let settingsDirty = false;
let cloudTools = null;
let cloudToolsBusy = false;
let updateInfo = null;
let updateBusy = false;
let connectionKey = "locked";
const publicFields = ["game_root", "rom_root", "download_root", "default_launch_options", "web_host", "web_port", "language", "share_resolver_url"];

function applyLanguage() {
  document.documentElement.lang = language;
  document.title = `DeckyGameser · ${t("title")}`;
  $("ui-language").value = language;
  for (const el of document.querySelectorAll("[data-i18n]")) setText(el, t(el.dataset.i18n));
  for (const attr of ["placeholder", "aria-label"]) {
    for (const el of document.querySelectorAll(`[data-i18n-${attr}]`)) el.setAttribute(attr, t(el.getAttribute(`data-i18n-${attr}`)));
  }
  connection($("connection").dataset.state, connectionKey);
  if (token) renderJobs([...rows.values()].map(({ job }) => job), false);
  renderSettingsState();
  renderCloudTools();
  if (deleteTarget) describeDeletion(rows.get(deleteTarget)?.job);
}

function storedToken() {
  try { return sessionStorage.getItem(storageKey) || ""; } catch { return ""; }
}

function storeToken(value) {
  try {
    if (value) sessionStorage.setItem(storageKey, value);
    else sessionStorage.removeItem(storageKey);
  } catch { /* Continue with an in-memory session if storage is blocked. */ }
}

function message(id, text, kind = "error") {
  const node = $(id);
  if (node.textContent !== text) node.textContent = text;
  node.dataset.kind = kind;
}

function connection(state, key) {
  connectionKey = key;
  $("connection").dataset.state = state;
  setText($("connection"), t(key));
}

class ApiError extends Error {
  constructor(text, status) {
    super(text);
    this.status = status;
  }
}

async function api(path, { method = "GET", body, key = token } = {}) {
  const headers = { Accept: "application/json", Authorization: `Bearer ${key}` };
  let response;
  try {
    if (body !== undefined) headers["Content-Type"] = "application/json";
    response = await fetch(path, {
      method, headers, body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store", credentials: "omit", redirect: "error", signal: AbortSignal.timeout(10000),
    });
  } catch {
    throw new ApiError(t("networkError"));
  }
  const data = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    const detail = typeof data?.error === "string" && data.error;
    throw new ApiError(detail || t("requestError", { status: response.status }), response.status);
  }
  return data;
}

function readJobs(data) {
  const jobs = Array.isArray(data) ? data : data?.jobs;
  if (!Array.isArray(jobs)) throw new ApiError(t("invalidJobs"));
  return jobs;
}

function authFailure(error) {
  if (error.status !== 401 && error.status !== 403) return false;
  lock(t("invalidToken"));
  return true;
}

function setSettingsOpen(open) {
  const button = $("toggle-settings");
  $("settings").hidden = !open;
  button.setAttribute("aria-expanded", String(open));
  button.dataset.i18n = open ? "hideSettings" : "showSettings";
  button.textContent = t(button.dataset.i18n);
}

function lock(text = "") {
  setSettingsOpen(false);
  ++session;
  clearTimeout(pollTimer);
  loadingJobs = false;
  deleteTarget = null;
  const dialog = $("delete-dialog");
  if (dialog.open) dialog.close();
  token = "";
  storeToken("");
  pending.clear();
  $("create-dialog").close();
  $("job-form").reset();
  syncJobKind();
  for (const info of rows.values()) releaseCover(info);
  $("games").replaceChildren();
  rows.clear();
  lastUpdate = null;
  lastCount = 0;
  settings = null;
  settingsBusy = false;
  settingsDirty = false;
  cloudTools = null;
  cloudToolsBusy = false;
  updateInfo = null;
  updateBusy = false;
  setText($("baidu-tool-status"), t("notInstalled"));
  setText($("quark-tool-status"), t("notInstalled"));
  setText($("quark-login-status"), "");
  $("quark-login-urls").textContent = "";
  setText($("current-version"), "…");
  setText($("latest-version"), "…");
  setText($("update-status"), "");
  $("update-changelog").hidden = true;
  $("update-changelog").textContent = "";
  $("update-progress").hidden = true;
  $("apply-update").hidden = true;
  $("check-update").disabled = false;
  message("update-message", "");
  $("settings-form").reset();
  syncSettings();
  $("jobs").replaceChildren();
  $("refresh").textContent = t("refresh");
  $("device-info").hidden = true;
  $("game-root").placeholder = t("defaultPlaceholder");
  $("workspace").hidden = true;
  $("disconnect").hidden = true;
  $("auth").hidden = false;
  $("archive-password").value = "";
  $("access-code").value = "";
  message("queue-message", "");
  message("form-message", "");
  message("auth-message", text);
  connection("locked", "locked");
  $("token").focus();
}

async function connect(key) {
  const current = ++session;
  const button = $("token-form").querySelector("button");
  button.disabled = true;
  button.textContent = t("connecting");
  message("auth-message", "");
  connection("locked", "connecting");
  try {
    const jobs = readJobs(await api("/api/jobs", { key }));
    if (current !== session) return;
    token = key;
    storeToken(key);
    $("token-form").reset();
    $("auth").hidden = true;
    $("workspace").hidden = false;
    $("disconnect").hidden = false;
    connection("online", "online");
    renderJobs(jobs);
    $("new-job").focus({ preventScroll: true });
    void loadSettings(current);
    void loadCloudTools(current);
    void loadUpdate(current);
    schedulePoll();
  } catch (error) {
    if (current !== session) return;
    if (!authFailure(error)) {
      connection("offline", "connectFailed");
      message("auth-message", error.message);
    }
  } finally {
    button.disabled = false;
    button.textContent = t("connect");
  }
}

function externalUrl(value) {
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) && !url.username && !url.password ? url.href : "";
  } catch { return ""; }
}

function syncSettings() {
  const form = $("settings-form");
  for (const field of publicFields) {
    const control = form.elements.namedItem(field);
    control.value = field === "language" ? locale(settings?.language) : settings?.[field] ?? "";
    if (field === "language") control.disabled = !settings?.editable;
    else control.readOnly = !settings?.editable;
  }
  for (const id of ["directory-settings", "web-settings", "cloud-settings", "cloudtools-settings", "update-settings", "art-settings"]) $(id).hidden = !settings;
  for (const id of ["resolver-token-edit", "archive-secrets-edit", "save-settings"]) $(id).hidden = !settings?.editable;
  for (const id of ["grid-key", "resolver-token", "archive-passwords"]) $(id).disabled = false;
  const root = settings?.game_root || "";
  setText($("default-root"), root);
  $("default-root-row").hidden = !root;
  $("steam-note").hidden = !settings;
  $("device-info").hidden = !settings;
  renderSettingsState();
}

function renderSettingsState() {
  const configured = (value) => t(value ? "secretConfigured" : "secretNotConfigured");
  setText($("settings-mode"), settingsBusy && !settings ? t("settingsLoading") : settings && !settings.editable ? t("settingsReadOnly") : "");
  setText($("resolver-status"), t(settings?.share_resolver_configured ? "resolverConfigured" : "resolverNotConfigured"));
  setText($("grid-key-status"), configured(settings?.steamgriddb_configured));
  setText($("resolver-token-status"), configured(settings?.share_resolver_token_configured));
  setText($("password-count"), t("passwordCount", { count: settings?.archive_password_count ?? 0 }));
  setText($("steam-note"), t("steamNote"));
  $("game-root").placeholder = settings?.game_root || t("defaultPlaceholder");
  $("launch-settings").hidden = !settings?.editable || !("default_launch_options" in settings);
  $("refresh-settings").disabled = settingsBusy;
  $("save-settings").disabled = settingsBusy || !settingsDirty;
}

function applySettings(data, forceLanguage = false) {
  if (!data || typeof data !== "object" || Array.isArray(data)) throw new ApiError(t("settingsError"));
  settings = data;
  settingsDirty = false;
  $("settings-form").reset();
  if (forceLanguage || !languageOverride) language = locale(data.language || navigator.language);
  syncSettings();
  applyLanguage();
  // Settings and cloud-tool status load concurrently after connect(); re-render the
  // cloud tools here so the install/login buttons reflect settings.editable no matter
  // which request finishes first (otherwise they can stay disabled when cloud status
  // arrives before settings).
  renderCloudTools();
}

async function loadSettings(current) {
  if (settingsBusy) return;
  if (settingsDirty && !window.confirm(t("discardSettings"))) return;
  settingsBusy = true;
  message("settings-message", "");
  renderSettingsState();
  try {
    const result = await api("/api/settings");
    if (current !== session) return;
    applySettings(result);
  } catch (error) {
    if (current !== session || authFailure(error)) return;
    message("settings-message", error.message || t("settingsError"));
  } finally {
    if (current === session) {
      settingsBusy = false;
      renderSettingsState();
    }
  }
}

async function saveSettings(event) {
  event.preventDefault();
  if (!token || settingsBusy || !settings?.editable) return;
  const form = event.currentTarget;
  const fields = new FormData(form);
  const body = Object.fromEntries(publicFields.map((field) => [field, fields.get(field).trim()]));
  body.web_port = Number(body.web_port);
  if ($("launch-settings").hidden) delete body.default_launch_options;
  if (body.share_resolver_url && !externalUrl(body.share_resolver_url)) {
    $("resolver-url").setCustomValidity(t("invalidUrl"));
    $("resolver-url").reportValidity();
    return;
  }
  for (const [field, clear] of [["steamgriddb_api_key", "clear-grid"], ["share_resolver_token", "clear-resolver"]]) {
    if ($(clear).checked) body[field] = "";
    else if (fields.get(field)?.trim()) body[field] = fields.get(field).trim();
  }
  const passwords = (fields.get("archive_passwords") || "").split(/\r?\n/u).filter((value) => value.length);
  if ($("clear-passwords").checked) body.archive_passwords = [];
  else if (passwords.length) body.archive_passwords = passwords;
  const current = session;
  settingsBusy = true;
  const groups = [...form.querySelectorAll("fieldset")];
  for (const group of groups) group.disabled = true;
  renderSettingsState();
  message("settings-message", t("saving"), "success");
  try {
    const result = await api("/api/settings", { method: "POST", body });
    if (current !== session) return;
    languageOverride = false;
    applySettings({ ...result, editable: result?.editable ?? true }, true);
    message("settings-message", t("saved"), "success");
  } catch (error) {
    if (current !== session || error.status === 401 && authFailure(error)) return;
    message("settings-message", error.status === 403 ? t("settingsReadOnly") : error.message);
  } finally {
    for (const group of groups) group.disabled = false;
    if (current === session) {
      settingsBusy = false;
      renderSettingsState();
    }
  }
}

async function loadCloudTools(current = session) {
  try {
    const result = await api("/api/cloudtools/status");
    if (current !== session) return;
    cloudTools = result;
  } catch (error) {
    if (current !== session || authFailure(error)) return;
    return;
  }
  renderCloudTools();
}

function toolStateKey(tool, install) {
  if (install?.state === "running") return "toolInstalling";
  if (install?.state === "error") return "toolInstallFailed";
  if (!tool?.installed) return "notInstalled";
  // BaiduPCS-Go reports a configured, usable account as "profile_detected" (the `who`
  // command returned a real uid). That is a signed-in account for practical purposes,
  // so treat it as signed in instead of misleading "not signed in".
  const state = tool.login?.state;
  return state === "signed_in" || state === "profile_detected" ? "signedIn" : "notSignedIn";
}

function renderCloudTools() {
  const data = cloudTools;
  setText($("baidu-tool-status"), data ? t(toolStateKey(data.baidu, data.baidu_install)) : "…");
  setText($("quark-tool-status"), data ? t(toolStateKey(data.quark, data.quark_install)) : "…");
  const busy = cloudToolsBusy || data?.baidu_install?.state === "running" || data?.quark_install?.state === "running";
  $("install-baidu").disabled = busy || !settings?.editable;
  $("install-quark").disabled = busy || !settings?.editable;
  $("baidu-login-fields").hidden = !data?.baidu?.installed || !settings?.editable;
  $("quark-login-fields").hidden = !data?.quark?.installed || !settings?.editable;
  const quarkLogin = data?.quark_login;
  if (quarkLogin?.state === "running") {
    setText($("quark-login-status"), t("quarkLoginRunning"));
    $("quark-login-urls").textContent = (quarkLogin.urls || []).join("  ");
  } else if (quarkLogin?.state === "done") {
    setText($("quark-login-status"), t("signedIn"));
    $("quark-login-urls").textContent = "";
  } else if (quarkLogin?.state === "failed") {
    setText($("quark-login-status"), t("quarkLoginFailed", { detail: quarkLogin.detail || "" }));
    $("quark-login-urls").textContent = "";
  } else {
    setText($("quark-login-status"), "");
    $("quark-login-urls").textContent = "";
  }
  $("mcp-endpoint").textContent = `${location.origin}/mcp`;
}

async function pollCloudTools(current, predicate, attempts = 90) {
  for (let i = 0; i < attempts; i++) {
    await new Promise((resolve) => setTimeout(resolve, 2000));
    if (current !== session) return;
    await loadCloudTools(current);
    if (predicate()) return;
  }
}

async function loadUpdate(current = session) {
  try {
    const result = await api("/api/update");
    if (current !== session) return;
    updateInfo = result;
    message("update-message", "");
  } catch (error) {
    if (current !== session || authFailure(error)) return;
    updateInfo = null;
    message("update-message", error.message || t("updateCheckFailed"));
  }
  renderUpdate();
  // Resume progress display if an update job is already running (e.g. page reload).
  try {
    const status = await api("/api/update/status");
    if (current === session && status?.running) {
      updateBusy = true;
      renderUpdate();
      void pollUpdate(current);
    }
  } catch {
    // Status endpoint unavailable: nothing to resume.
  }
}

function renderUpdate() {
  const info = updateInfo;
  setText($("current-version"), info?.current || "…");
  setText($("latest-version"), info?.latest || "…");
  setText($("update-status"), updateBusy ? t("updateRunning")
    : info ? (info.update_available ? t("updateAvailable", { version: info.latest }) : t("updateUpToDate"))
      : "");
  const changelog = $("update-changelog");
  changelog.hidden = !info?.changelog;
  changelog.textContent = info?.changelog || "";
  $("check-update").disabled = updateBusy;
  $("apply-update").hidden = !info?.update_available || updateBusy;
}

async function checkUpdate() {
  if (!token || updateBusy) return;
  setText($("update-status"), t("updateChecking"));
  message("update-message", "");
  await loadUpdate(session);
}

async function applyUpdate() {
  if (!token || updateBusy || !updateInfo?.update_available) return;
  updateBusy = true;
  message("update-message", t("updateStarting"));
  renderUpdate();
  $("update-progress").hidden = false;
  $("update-progress").value = 0;
  try {
    await api("/api/update", { method: "POST", body: {} });
    await pollUpdate(session);
  } catch (error) {
    if (!authFailure(error)) message("update-message", error.message || t("updateFailed"));
    updateBusy = false;
    renderUpdate();
  }
}

async function pollUpdate(current, attempts = 300) {
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    let status;
    try {
      status = await api("/api/update/status");
    } catch (error) {
      if (current !== session || authFailure(error)) return;
      message("update-message", error.message || t("updateFailed"));
      break;
    }
    if (current !== session) return;
    const progress = $("update-progress");
    progress.hidden = false;
    progress.value = status.progress || 0;
    setText($("update-status"), status.detail
      || t(status.phase === "installing" ? "updateInstalling" : "updateDownloading"));
    if (status.phase === "done") {
      message("update-message", `${t("updateDone", { version: status.result?.version || "" })} ${t("updateRestartHint")}`, "success");
      updateInfo = null;
      break;
    }
    if (status.phase === "failed") {
      message("update-message", status.error || t("updateFailed"));
      break;
    }
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
  if (current === session) {
    updateBusy = false;
    renderUpdate();
  }
}

async function installCloudTool(provider) {
  if (!token || cloudToolsBusy || !settings?.editable) return;
  cloudToolsBusy = true;
  message("settings-message", t("installStarted"));
  renderCloudTools();
  try {
    await api("/api/cloudtools/install", { method: "POST", body: { provider } });
    const current = session;
    await pollCloudTools(current, () => ["done", "error"].includes(cloudTools?.[`${provider}_install`]?.state));
    const job = cloudTools?.[`${provider}_install`];
    if (current === session) {
      message("settings-message", job?.state === "done"
        ? job.detail || t("installDone") : t("installFailed", { detail: job?.detail || "" }));
    }
  } catch (error) {
    if (!authFailure(error)) message("settings-message", error.message);
  } finally {
    cloudToolsBusy = false;
    renderCloudTools();
  }
}

$("install-baidu").addEventListener("click", () => void installCloudTool("baidu"));
$("install-quark").addEventListener("click", () => void installCloudTool("quark"));
$("check-update").addEventListener("click", () => void checkUpdate());
$("apply-update").addEventListener("click", () => void applyUpdate());

$("login-baidu").addEventListener("click", async () => {
  const bduss = $("baidu-bduss").value.trim();
  const stoken = $("baidu-stoken").value.trim();
  if (!bduss || !stoken) {
    message("settings-message", t("baiduLoginNeeded"));
    return;
  }
  try {
    await api("/api/cloudtools/login", { method: "POST", body: { provider: "baidu", bduss, stoken } });
    $("baidu-bduss").value = "";
    $("baidu-stoken").value = "";
    message("settings-message", t("loginDone"), "success");
    await loadCloudTools(session);
  } catch (error) {
    if (!authFailure(error)) message("settings-message", error.message);
  }
});

$("login-quark").addEventListener("click", async () => {
  const current = session;
  try {
    const body = { provider: "quark" };
    const code = $("quark-token").value.trim();
    if (code) body.token = code;
    await api("/api/cloudtools/login", { method: "POST", body });
    $("quark-token").value = "";
    await pollCloudTools(current, () => ["done", "failed"].includes(cloudTools?.quark_login?.state));
  } catch (error) {
    if (current === session && !authFailure(error)) message("settings-message", error.message);
  }
});

function schedulePoll() {
  clearTimeout(pollTimer);
  if (token && !document.hidden && !loadingJobs) {
    pollTimer = setTimeout(() => void refreshJobs(), 2500);
  }
}

async function refreshJobs(force = false) {
  if (!token || (!force && (loadingJobs || pending.size))) return schedulePoll();
  clearTimeout(pollTimer);
  const current = session;
  const version = ++refreshVersion;
  const refresh = $("refresh");
  loadingJobs = true;
  if (force) refresh.textContent = t("refreshing");
  try {
    const jobs = readJobs(await api("/api/jobs"));
    if (current !== session || version !== refreshVersion) return;
    connection("online", "online");
    renderJobs(jobs);
  } catch (error) {
    if (current !== session || version !== refreshVersion || authFailure(error)) return;
    connection("offline", "offline");
    $("queue-meta").textContent = t("queueStale", { time: lastUpdate?.toLocaleTimeString(language, { hour12: false }) || "—" });
    if (!lastCount) {
      $("queue-empty-title").textContent = t("queueError");
      $("queue-empty-note").textContent = t("queueErrorHint");
    }
  } finally {
    if (current === session && version === refreshVersion) {
      loadingJobs = false;
      refresh.textContent = t("refresh");
      schedulePoll();
    }
  }
}

function node(tag, className, text = "") {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text) element.textContent = text;
  return element;
}

function createRow() {
  const row = node("li");
  const head = node("div", "job-head");
  const title = node("h3");
  const status = node("span", "job-state");
  head.append(title, status);
  const line = node("div", "progress-line");
  const progress = node("progress");
  progress.max = 100;
  const percent = node("span", "percent");
  percent.setAttribute("aria-hidden", "true");
  line.append(progress, percent);
  const detail = node("p", "job-detail");
  const warning = node("p", "job-warning");
  const executable = node("p", "job-meta");
  const appId = node("p", "job-meta");
  const controls = node("div", "actions");
  row.append(head, line, detail, warning, executable, appId, controls);
  return { row, title, status, progress, percent, detail, warning, executable, appId, controls };
}

function setText(element, value) {
  if (element.textContent !== value) element.textContent = value;
}

function optionalText(element, value, prefix = "") {
  element.hidden = !value;
  setText(element, value ? `${prefix}${value}` : "");
}

function jobState(job) {
  const rom = job?.kind === "rom";
  if (!rom && job?.status === "deleting" && job.steam_blocked === true) return ["deletingBlocked", "delete"];
  if (!statuses.has(job?.status)) return ["unknown"];
  const actions = statuses.get(job.status).filter((action) => action !== "retry_steam" || !rom && job.steam_blocked);
  return [rom && job.status === "installed" ? "romInstalled" : job.status, ...actions];
}

const covers = new IntersectionObserver(entries => {
  for (const {target, isIntersecting} of entries) {
    if (!isIntersecting) continue;
    covers.unobserve(target);
    const info = rows.get(target.dataset.id);
    if (info?.cover === target) void loadCover(info);
  }
}, {rootMargin: '240px'});

function releaseCover(info) {
  if (info.cover) covers.unobserve(info.cover);
  info.request?.abort();
  if (info.url) URL.revokeObjectURL(info.url);
}

async function loadCover(info) {
  const request = info.request = new AbortController();
  try {
    const response = await fetch(`/api/jobs/${encodeURIComponent(info.job.id)}/cover`, {
      headers: { Authorization: `Bearer ${token}` }, credentials: 'omit', redirect: 'error', signal: request.signal,
    });
    if (!response.ok) return;
    const blob = await response.blob();
    if (request.signal.aborted || !['image/png', 'image/jpeg'].includes(blob.type)) return;
    const image = node('img');
    image.alt = '';
    image.onload = () => info.cover.replaceChildren(image);
    image.src = info.url = URL.createObjectURL(blob);
  } catch { /* Keep the title artwork when the provider is unavailable. */ }
}

function createCard(id, job, name) {
  const info = createRow();
  const cover = info.cover = node('div', 'poster', name);
  cover.dataset.id = id;
  cover.setAttribute('aria-hidden', 'true');
  const details = node('details');
  info.summary = node('summary');
  details.append(info.summary, info.executable, info.appId, info.detail);
  info.row.replaceChildren(cover, info.title, info.status, info.warning, details, info.controls);
  if (job.kind !== 'rom') covers.observe(cover);
  return info;
}

function renderJobs(jobs, received = true) {
  const counts = {jobs: 0, games: 0};
  const seen = new Set();
  for (const job of jobs) {
    if (!job || (typeof job.id !== "string" && typeof job.id !== "number")) continue;
    const id = String(job.id);
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const installed = job.status === 'installed';
    const list = installed ? 'games' : 'jobs';
    const name = job.name || t('unnamed');
    let info = rows.get(id);
    if (info && Boolean(info.cover) !== installed) {
      releaseCover(info);
      info.row.remove();
      info = null;
    }
    info ||= installed ? createCard(id, job, name) : createRow();
    if (installed) setText(info.summary, t('gameInfo'));
    rows.set(id, info);
    info.job = job;
    const [status, ...available] = jobState(job);
    setText(info.title, name);
    setText(info.status, t(status));
    info.status.dataset.status = job.status || "unknown";
    const percent = Number.isFinite(job.progress) ? Math.round(Math.max(0, Math.min(100, job.progress))) : null;
    info.progress.setAttribute("aria-label", t("progress", { name }));
    if (percent === null) info.progress.removeAttribute("value");
    else info.progress.value = percent;
    setText(info.percent, percent === null ? "—" : `${percent}%`);
    optionalText(info.detail, job.detail);
    optionalText(info.warning, job.warning, t("warning"));
    optionalText(info.executable, job.kind === "rom" ? job.rom_path || job.executable : job.executable, t(job.kind === "rom" ? "romPath" : "executable"));
    optionalText(info.appId, job.kind !== "rom" && job.steam_app_id, t("appId"));
    
    // Job waits for a launcher choice: open the selection dialog once per job.
    if (job.status === 'awaiting_entry' && Array.isArray(job.executable_candidates) && job.executable_candidates.length > 0
        && executableDialogJobId !== id && !$('executable-dialog').open) {
      showExecutableDialog(id, job);
    }
    
    const next = $(list).children[counts[list]++] || null;
    if (info.row !== next) $(list).insertBefore(info.row, next);
    updateControls(id, info, name, available);
  }
  for (const [id, { row }] of rows) {
    if (seen.has(id)) continue;
    if (row.contains(document.activeElement)) $(rows.get(id).cover ? 'library' : 'queue').focus();
    releaseCover(rows.get(id));
    row.remove();
    rows.delete(id);
  }
  lastCount = counts.jobs;
  setText($('library-count'), String(counts.games));
  $('library-empty').hidden = counts.games > 0;
  if (received) lastUpdate = new Date();
  const time = lastUpdate?.toLocaleTimeString(language, { hour12: false }) || "—";
  $("queue-meta").textContent = connectionKey === "offline" ? t("queueStale", { time }) : t("queueMeta", { count: lastCount, time });
  $("queue-empty").hidden = lastCount > 0;
  $("queue-empty-title").textContent = t("queueEmpty");
  $("queue-empty-note").textContent = t("queueEmptyHint");
}

function describeDeletion(job) {
  setText($('delete-heading'), t(job?.status === 'installed' ? 'removeInstalled' : 'deleteHeading'));
  setText($("delete-description"), t(job?.kind === "rom" ? "deleteRom" : "deleteGame", { name: job?.name || t("unnamed") }));
}

function updateControls(id, info, name, available) {
  const signature = JSON.stringify([name, available, language]);
  if (info.controls.dataset.signature !== signature) {
    const hadFocus = info.controls.contains(document.activeElement);
    const active = document.activeElement?.dataset.action;
    info.controls.replaceChildren(...available.map((action) => {
      const button = node("button", action === "delete" ? "danger" : "", t(action));
      button.type = "button";
      button.dataset.action = action;
      button.setAttribute("aria-label", `${t(action)}: ${name}`);
      button.addEventListener("click", () => {
        if (action === "delete") {
          deleteTarget = id;
          describeDeletion(info.job);
          $("delete-dialog").returnValue = "cancel";
          $("delete-dialog").showModal();
        } else if (action === "select_entry") {
          showExecutableDialog(id, info.job);
        } else void perform(id, action);
      });
      return button;
    }));
    if (hadFocus) {
      const controls = [...info.controls.children];
      (controls.find((button) => button.dataset.action === active) || controls[0] || $("queue")).focus();
    }
    info.controls.dataset.signature = signature;
  }
  info.controls.hidden = !available.length;
  const active = pending.get(id);
  for (const button of info.controls.children) {
    const action = button.dataset.action;
    button.disabled = Boolean(active);
    setText(button, active === action ? t("actionBusy") : t(action));
  }
}

async function perform(id, action) {
  const info = rows.get(id);
  const [, ...available] = jobState(info?.job);
  if (!token || !info || !available.includes(action) || pending.has(id)) return;
  const current = session;
  pending.set(id, action);
  updateControls(id, info, info.job.name || t("unnamed"), available);
  message("queue-message", "");
  try {
    await api(`/api/jobs/${encodeURIComponent(id)}/${action}`, { method: "POST" });
    if (current === session) message("queue-message", t("actionSent"), "success");
  } catch (error) {
    if (current === session && !authFailure(error)) message("queue-message", error.message);
  } finally {
    if (current === session) {
      pending.delete(id);
      for (const button of info.controls.children) {
        button.disabled = false;
        setText(button, t(button.dataset.action));
      }
      await refreshJobs(true);
    }
  }
}

const lines = (value) => value.split(/\r?\n/u).map((part) => part.trim()).filter(Boolean);
const providerFor = (value) => {
  if (!/^https:\/\//iu.test(value) || /[\s\\]/u.test(value)) return null;
  try {
    const url = new URL(value);
    return url.hostname && !url.username && !url.password ? providerByHost.get(url.hostname) || "direct" : null;
  } catch { return null; }
};

function syncJobKind() {
  const rom = $("job-kind").value === "rom";
  $("rom-hint").hidden = !rom;
  $("game-options").hidden = rom;
  if (rom) $("game-options").open = false;
  for (const control of $("game-options").querySelectorAll("input, textarea, select")) control.disabled = rom;
  sourceError("");
}

function syncJobMode() {
  syncJobKind();
  const update = $("job-mode").value === "update";
  $("update-target-field").hidden = !update;
  $("job-kind").disabled = update;
  if (update) $("job-kind").value = "game";
  $("game-name").required = !update;
  if (update) $("game-name").setCustomValidity("");
  for (const field of $("game-options").querySelectorAll(".field")) {
    field.hidden = update && !field.querySelector("#archive-password");
  }
  if (update) {
    $("game-options").hidden = false;
    $("game-options").open = true;
  }
  sourceError("");
}

function sourceError(text) {
  message("source-error", text);
  const links = $("links");
  if (text) {
    links.setAttribute("aria-invalid", "true");
    links.focus();
  } else {
    links.removeAttribute("aria-invalid");
  }
}

async function runSubmit(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $("submit-job");
  if (!token || button.disabled) return;
  message("form-message", "");
  const fields = new FormData(form);
  const mode = $("job-mode").value === "update" ? "update" : "install";
  const name = fields.get("name").trim();
  const links = lines(fields.get("links"));
  const kind = mode === "update" ? "game" : fields.get("kind");
  if (mode === "install" && !name) {
    $("game-name").setCustomValidity(t("nameRequired"));
    $("game-name").reportValidity();
    return;
  }
  const providers = new Set(links.map(providerFor));
  if (!links.length || providers.has(null)) return sourceError(t("linksInvalid"));
  if (providers.size > 1) return sourceError(t("mixedProviders"));
  if (mode === "update" && !(fields.get("target") || "").trim()) {
    message("form-message", t("targetRequired"));
    $("update-target").focus();
    return;
  }
  if (kind === "rom") {
    if (links.length !== 1) return sourceError(t("romInvalid"));
    if (providers.has("direct")) {
      try {
        const file = decodeURIComponent(new URL(links[0]).pathname.split("/").at(-1));
        if (/[/\\]/u.test(file) || !/\.(nsp|xci)$/iu.test(file)) return sourceError(t("romInvalid"));
      } catch {
        return sourceError(t("romInvalid"));
      }
    }
  }
  sourceError("");
  const body = mode === "update"
    ? { mode: "update", target: fields.get("target").trim(), links }
    : { name, links, kind };
  if (!providers.has("direct") && fields.get("access_code")) body.access_code = fields.get("access_code");
  if (mode === "update") {
    const password = fields.get("archive_password");
    if (password) body.archive_password = password;
  } else if (kind === "game") {
    body.input_mode = fields.get("input_mode");
    body.proton = fields.get("proton").trim();
    for (const field of ["entrypoint", "genre", "game_root"]) {
      const value = fields.get(field).trim();
      if (value) body[field] = value;
    }
    const password = fields.get("archive_password");
    if (password) body.archive_password = password;
    const gridId = fields.get("art_id");
    if (gridId) {
      const value = Number(gridId);
      if (!Number.isSafeInteger(value) || value < 1 || value > 2147483647) {
        message("form-message", t("gridInvalid"));
        $("grid-id").focus();
        return;
      }
      body[$('art-source').value] = value;
    }
  }
  const current = session;
  button.disabled = true;
  button.textContent = mode === "update" ? t("submitting") : t("submitting");
  try {
    await api("/api/jobs", { method: "POST", body });
    if (current !== session) return;
    form.reset();
    syncJobMode();
    $('game-options').open = false;
    $('create-dialog').close();
    message('queue-message', t('submitted'), 'success');
    await refreshJobs(true);
  } catch (error) {
    if (current === session && !authFailure(error)) message($('create-dialog').open ? 'form-message' : 'queue-message', error.message);
  } finally {
    button.disabled = false;
    button.textContent = t($("job-mode").value === "update" ? "submitUpdate" : "submit");
  }
}

$("token-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (event.currentTarget.querySelector("button").disabled) return;
  const value = $("token").value.trim();
  if (value) void connect(value);
  else message("auth-message", t("tokenRequired"));
});
$("disconnect").addEventListener("click", () => lock());
$("refresh").addEventListener("click", () => {
  if (!token) return;
  message("queue-message", "");
  void refreshJobs(true);
});
$("ui-language").addEventListener("change", (event) => {
  language = locale(event.currentTarget.value);
  languageOverride = true;
  applyLanguage();
});
$("toggle-settings").addEventListener("click", () => setSettingsOpen($("settings").hidden));
$("refresh-settings").addEventListener("click", () => { if (token) void loadSettings(session); });
$("settings-form").addEventListener("submit", saveSettings);
$("settings-form").addEventListener("input", (event) => {
  event.target.setCustomValidity?.("");
  settingsDirty = true;
  for (const [clear, input] of [["clear-grid", "grid-key"], ["clear-resolver", "resolver-token"], ["clear-passwords", "archive-passwords"]]) {
    $(input).disabled = $(clear).checked;
  }
  renderSettingsState();
});
$('new-job').addEventListener('click', () => {
  $('create-dialog').showModal();
  $('create-dialog').scrollTop = 0;
  $('game-name').focus({preventScroll: true});
});
$('cancel-job').addEventListener('click', () => $('create-dialog').close());
$("job-kind").addEventListener("change", syncJobKind);
$("job-mode").addEventListener("change", syncJobMode);
$("job-form").addEventListener("submit", runSubmit);
function syncArt() {
  const title = $('game-name').value.trim();
  $('steamdb-search').hidden = !title;
  $('steamdb-search').href = 'https://steamdb.info/search/?' + new URLSearchParams({a:'all', q:title});
  $('grid-id').placeholder = $('art-source').value === 'steam_store_id' ? 'AppID' : 'Grid ID';
}
$('art-source').addEventListener('change', () => { $('grid-id').value = ''; syncArt(); });
$('job-form').addEventListener('reset', () => queueMicrotask(syncArt));
$("game-name").addEventListener("input", () => { $("game-name").setCustomValidity(""); syncArt(); });
$("links").addEventListener("input", () => sourceError(""));

// QR code mode switching
const sourceModeRadios = document.querySelectorAll('input[name="source-mode"]');
sourceModeRadios.forEach(radio => {
  radio.addEventListener('change', (e) => {
    const mode = e.target.value;
    if (mode === 'qrcode') {
      $('link-input-mode').hidden = true;
      $('qrcode-input-mode').hidden = false;
      $('links').required = false;
    } else {
      $('link-input-mode').hidden = false;
      $('qrcode-input-mode').hidden = true;
      $('links').required = true;
    }
    sourceError('');
  });
});

// QR code file upload preview
$('qrcode-upload').addEventListener('change', async (e) => {
  const file = e.target.files[0];
  if (!file) {
    $('qrcode-preview').hidden = true;
    return;
  }
  
  const reader = new FileReader();
  reader.onload = (event) => {
    $('qrcode-image').src = event.target.result;
    $('qrcode-preview').hidden = false;
  };
  reader.readAsDataURL(file);
  sourceError('');
});

// Clear QR code
$('clear-qrcode').addEventListener('click', () => {
  $('qrcode-upload').value = '';
  $('qrcode-preview').hidden = true;
  sourceError('');
});

// Executable selection dialog
let executableDialogJobId = null;

function showExecutableDialog(jobId, job) {
  executableDialogJobId = jobId;
  const list = $('executable-list');
  list.innerHTML = '';
  
  for (const candidate of job.executable_candidates) {
    const label = document.createElement('label');
    label.className = 'radio-label';
    
    const radio = document.createElement('input');
    radio.type = 'radio';
    radio.name = 'executable-choice';
    radio.value = candidate;
    radio.required = true;
    
    const span = document.createElement('span');
    span.textContent = candidate;
    
    label.appendChild(radio);
    label.appendChild(span);
    list.appendChild(label);
  }
  
  $('executable-dialog').showModal();
}

$('confirm-executable').addEventListener('click', async () => {
  const selected = document.querySelector('input[name="executable-choice"]:checked');
  if (!selected) {
    alert(t('selectOneExecutable'));
    return;
  }
  
  const current = session;
  try {
    await api(`/api/jobs/${encodeURIComponent(executableDialogJobId)}/select_entry`, {
      method: 'POST', body: { entry: selected.value },
    });
    
    $('executable-dialog').close();
    executableDialogJobId = null;
    if (current === session) await refreshJobs(true);
  } catch (error) {
    if (current === session && !authFailure(error)) alert(error.message);
  }
});

$('cancel-executable').addEventListener('click', () => {
  $('executable-dialog').close();
});

$("delete-dialog").addEventListener("close", (event) => {
  const id = deleteTarget;
  deleteTarget = null;
  if (id !== null && event.currentTarget.returnValue === "delete") void perform(id, "delete");
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) clearTimeout(pollTimer);
  else if (token) void refreshJobs();
});

const hash = new URLSearchParams(location.hash.slice(1));
const incoming = hash.get("token");
if (hash.has("token")) history.replaceState(null, "", `${location.pathname}${location.search}`);
const initialToken = incoming?.trim() || storedToken();
applyLanguage();
syncJobMode();
if (initialToken) {
  $("token").value = initialToken;
  void connect(initialToken);
}
