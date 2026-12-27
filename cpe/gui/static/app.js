// Search window behaviour. Every visible word comes from the catalog of the chosen
// language (AGENTS.md "Language"); source text is shown exactly as the server sends it,
// whatever the language, so choosing zh-Hans never converts characters.
"use strict";

const PAGE = 100; // bounded cards per result page
let catalog = {};

// Translated source links and import status can change the fixed dock's height.
// Reserve its actual size so the last card remains reachable at every width.
const dock = document.querySelector(".dock");
let dockFrame = null;
// Writing padding during resize delivery can resize the dock again in that same
// cycle. Coalesce writes into the next frame and leave an unchanged value alone.
const reserveDock = () => {
  if (dockFrame !== null) return;
  dockFrame = requestAnimationFrame(() => {
    dockFrame = null;
    const space = `${Math.ceil(dock.getBoundingClientRect().height) + 40}px`;
    const style = document.documentElement.style;
    if (style.getPropertyValue("--dock-space") !== space) style.setProperty("--dock-space", space);
  });
};
if (typeof ResizeObserver === "function") new ResizeObserver(reserveDock).observe(dock);
else window.addEventListener("resize", reserveDock);
reserveDock();

// These are the only catalog strings that other copy may name. Resolve a
// reference from the raw catalog value, never through t(), so a label cannot
// recurse into itself; call-site variables still win. Keep this map closed:
// allowing arbitrary catalog references would turn copy into a template language.
const UI_REF_KEYS = Object.freeze({
  single_search: "search.single",
  compound_search: "search.compound",
  sources_page: "nav.sources",
});

function uiRefs() {
  const refs = {};
  for (const [name, key] of Object.entries(UI_REF_KEYS)) {
    refs[name] = catalog[key] ?? key;
  }
  return refs;
}

// Count-dependent copy keeps its general form under the plain key and a form
// for another CLDR plural category under `${key}.<category>` (English needs
// only `.one`). Every locale carries the same keys, so a locale without
// grammatical number repeats the plain text there. Selecting by the raw count
// keeps "1 pattern" and "2 patterns" apart; a missing form falls back to the
// plain key rather than showing nothing.
const pluralRules = new Map();
function pluralKey(key, count) {
  if (count === undefined) return key;
  const lang = (typeof document === "object" && document.documentElement?.lang) || "en";
  let category = "other";
  try {
    if (!pluralRules.has(lang)) pluralRules.set(lang, new Intl.PluralRules(lang));
    category = pluralRules.get(lang).select(Number(count));
  } catch { /* An unknown language tag keeps the plain key. */ }
  const form = `${key}.${category}`;
  return category !== "other" && Object.prototype.hasOwnProperty.call(catalog, form) ? form : key;
}

// count, when given, picks the plural form (pluralKey); vars still carry the
// displayed (formatted) numbers.
function t(key, vars = {}, count) {
  const text = catalog[pluralKey(key, count)] ?? key;
  const values = { ...uiRefs(), ...vars };
  // Leave an unresolved token visible rather than hiding a catalog drift as a
  // blank label; tests and rendering checks can then point at the missing value.
  return text.replace(/\{(\w+)\}/g, (match, name) =>
    Object.prototype.hasOwnProperty.call(values, name) ? String(values[name] ?? "") : match);
}

function errorText(code, vars = {}) {
  const key = `error.${code}`;
  return t(Object.prototype.hasOwnProperty.call(catalog, key) ? key : "error.source_internal", vars);
}

// Interface segments shown side by side are joined by the catalog's pattern, so
// each language chooses the separator. Never join source-text values with it:
// the interface language must not change how source text is displayed.
function joinText(parts) {
  return parts.length ? parts.reduce((first, second) => t("list.join", { first, second })) : "";
}

// Whole sentences shown as one status line, joined by the catalog's pattern:
// Japanese and Chinese put no space between sentences, so a literal " " would
// show one there. Each part must end its own sentence (the catalog supplies the
// full stop); a part without one runs into the next sentence in those locales.
function joinSentences(parts) {
  return parts.length ? parts.reduce((first, second) => t("sentence.join", { first, second })) : "";
}

async function openSourceLink(url) {
  try {
    if (await api().open_link(url) === true) return true;
  } catch { /* The bridge and the OS opener have the same recovery action. */ }
  const dialog = document.getElementById("link-error-dialog");
  document.getElementById("link-error-address").value = String(url);
  if (!dialog.open) dialog.showModal();
  return false;
}

function numberText(value) {
  const locale = (typeof document !== "undefined" && document.documentElement?.lang) || "en";
  return Number(value).toLocaleString(locale);
}

// The named counts in values, formatted like numberText for the interface
// language. Other values (titles, paths, phrases) pass through unchanged.
function numberVars(values, ...names) {
  const out = { ...values };
  for (const name of names) if (typeof out[name] === "number") out[name] = numberText(out[name]);
  return out;
}

// Only marked interface copy groups these closed label references. Keep every
// character literal: neither catalog text nor a control label becomes HTML.
function uiCopyRuns(key) {
  const text = catalog[key] ?? key;
  const refs = uiRefs();
  const runs = [];
  let cursor = 0;
  // Quote marks and an attached Korean particle belong to the same inline
  // unit; otherwise the new span introduces a break before the particle.
  for (const match of text.matchAll(/([\p{Ps}\p{Pi}]?)\{(\w+)\}([\p{Pe}\p{Pf}]?)([\p{Script=Hangul}]*)/gu)) {
    if (!Object.prototype.hasOwnProperty.call(UI_REF_KEYS, match[2])) continue;
    if (match.index > cursor) runs.push({ text: text.slice(cursor, match.index), control: false });
    runs.push({ text: match[1] + refs[match[2]] + match[3] + match[4], control: true,
      reference: match[2], prefix: match[1], label: refs[match[2]], suffix: match[3] + match[4] });
    cursor = match.index + match[0].length;
  }
  if (cursor < text.length) runs.push({ text: text.slice(cursor), control: false });
  return runs;
}

// Catalog text for every marked element under root (the page, or a new panel).
function i18nVars(el) {
  if (!el.dataset.i18nVars) return undefined;
  try { return JSON.parse(el.dataset.i18nVars); } catch { return undefined; }
}
function translate(root) {
  root.querySelectorAll("[data-i18n]").forEach(el => {
    if (!el.hasAttribute("data-ui-copy")) { el.textContent = t(el.dataset.i18n, i18nVars(el)); return; }
    const fragment = document.createDocumentFragment();
    for (const run of uiCopyRuns(el.dataset.i18n)) {
      if (!run.control) { fragment.append(document.createTextNode(run.text)); continue; }
      const label = document.createElement("span");
      label.className = "ui-control-name";
      if (el.dataset.uiCopyAction === "sources" && run.reference === "sources_page") {
        const action = document.createElement("button");
        action.type = "button";
        action.id = "welcome-sources";
        action.className = "inline-view-link";
        action.textContent = run.label;
        action.setAttribute("aria-label", t("sources.choose"));
        action.addEventListener("click", () => showView("sources"));
        label.append(run.prefix, action, run.suffix);
      } else label.textContent = run.text;
      fragment.append(label);
    }
    el.replaceChildren(fragment);
  });
  root.querySelectorAll("[data-i18n-aria]").forEach(el => { el.setAttribute("aria-label", t(el.dataset.i18nAria, i18nVars(el))); });
  root.querySelectorAll("[data-i18n-placeholder]").forEach(el => { el.placeholder = t(el.dataset.i18nPlaceholder, i18nVars(el)); });
  root.querySelectorAll("[data-i18n-title]").forEach(el => { el.title = t(el.dataset.i18nTitle, i18nVars(el)); });
}

function applyCatalog() {
  translate(document);
  labelDocuskyOptions();
  updateHint();
  syncPatternBuilderControls?.();
  syncPatternFile();
  if (typeof syncNormalizationLabels === "function") syncNormalizationLabels();
  if (typeof renderPatternPresets === "function") renderPatternPresets();
  showLibrary();
  updateSource();
  if (currentView === "search") renderAll();
  else resultsNeedTranslation = true;
  updateSelectionNotice();
  syncSearchStatus();
  syncExportStatus();
  syncExportOverwriteDialog();
  // review.js loads after this file; a catalog applied before it has run has no
  // review status lines to rewrite, and naming reviewUI then would throw.
  if (typeof reviewUI !== "undefined") reviewUI.retranslate();
  renderWorkFinder();
  updateExternalProvider();
  updateExternal();
  updateLanguageList();
  updateSortStatus();
  const startupBox = typeof document.getElementById === "function" ? document.getElementById("startup-error") : null;
  if (startupBox && !startupBox.classList.contains("is-inactive")) {
    setLiveStatusText(document.getElementById("startup-error-text"), t("error.start_failed"));
  }
  refreshSourceGuide();
  placeSourceGuide();
}

// The window's in-process bridge to cpe.gui.app.Api (no network involved).
function api() { return window.pywebview.api; }

let languageRequestId = 0;
async function setLanguage(code) {
  const reqId = ++languageRequestId;
  const newCatalog = await api().catalog(code);
  if (reqId !== languageRequestId) return false;
  if (!newCatalog) throw new Error("catalog unavailable");
  catalog = newCatalog;
  currentLanguage = code;
  document.documentElement.lang = code;
  applyCatalog();
  try { await api().set_title(t("app.title")); } catch {}
  return true;
}

const VIEW_NAMES = ["search", "sources", "import", "language"];
let currentView = "search";
let resultsNeedTranslation = false;
function viewElement(name) { return document.getElementById(`view-${name}`); }
function showView(name, { focus = true } = {}) {
  if (!VIEW_NAMES.includes(name)) return;
  // A modal dialog owns Escape and focus while it is open. Do not move the
  // screen underneath it. The split reading pane is an open dialog too, but it
  // is part of the search view and closes when that view is left.
  if (document.querySelector("dialog:modal") && name !== currentView) return;
  if (name !== "search") globalThis.workspaceUI?.closePane?.();
  if ((name !== "sources" || currentView !== "sources") && typeof closeSourceGuide === "function") closeSourceGuide({ restoreFocus: false });
  currentView = name;
  VIEW_NAMES.forEach(code => {
    viewElement(code)?.classList.toggle("is-hidden", code !== name);
  });
  document.querySelectorAll(".top-nav [data-view]").forEach(button => {
    const active = button.dataset.view === name;
    button.classList.toggle("is-active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  if (name === "search" && resultsNeedTranslation) { renderAll(); resultsNeedTranslation = false; }
  if (name === "sources") autoLoadSavedSlots();
  if (name === "import") {
    showImportProviders(false);
    refreshHistoryAvailability();
  }
  if (name === "language") updateLanguageList();
  if (!focus) return;
  if (name === "search") {
    globalThis.workspaceUI?.reveal();
    const currentMode = document.querySelector('input[name=mode]:checked')?.value;
    document.getElementById(
      currentMode === "words" ? "query" : currentMode === "pattern" ? "pattern-term-0" : "first"
    )?.focus();
  } else {
    viewElement(name)?.querySelector("h2")?.focus();
  }
}
document.addEventListener("keydown", event => {
  // IME cancellation belongs to the input, and a held Escape must not traverse
  // several screens. A child control may already own this key as well.
  if (event.isComposing || event.keyCode === 229 || event.repeat || event.defaultPrevented) return;
  if (event.key !== "Escape" || document.querySelector("dialog:modal")) return;
  if ((currentView === "sources" || currentView === "search") && closeSourceGuide()) {
    event.preventDefault();
    return;
  }
  if (currentView === "import" && !document.getElementById("import-providers").classList.contains("is-hidden")) {
    event.preventDefault();
    showImportProviders(false);
    return;
  }
  if (currentView !== "search") {
    event.preventDefault();
    showView("search");
  }
});
function showImportProviders(open) {
  document.getElementById("import-providers").classList.toggle("is-hidden", !open);
  document.querySelector("#view-import .import-menu").classList.toggle("is-hidden", open);
  if (open) document.getElementById("import-providers-title")?.focus();
  else document.getElementById("import-originals")?.focus();
}

let library = { text_count: 0, folder: "", skipped: [], skipped_count: 0 };
let localState = { active: "", busy: false, selected: [], libraries: [] };
let languages = [];
let currentLanguage = "en";
let localBusy = false;
let savingSources = false;
let sourcesSaveQueued = false;
const LOCAL_SOURCES = ["local", "local2", "local3", "local4"];
function localInfo(code) { return localState.libraries.find(item => item.id === code); }
// text_count is what the bridge sends now; the fallback keeps older fixtures and
// cached page state readable while a folder is being replaced.
function textCount(info) { return info?.text_count ?? info?.texts?.length ?? 0; }
function skippedCount(info) { return info?.skipped_count ?? info?.skipped?.length ?? 0; }
function activeLocalReady() {
  const info = localInfo(localState.active);
  return Boolean(info?.configured && !info.load_error);
}
const autoLoadTried = new Set();
const loadingSlots = new Set();
const localBusyTasks = new Set();
function beginLocalBusy(task = Symbol()) {
  const token = typeof task === "string" ? Symbol(task) : task;
  localBusyTasks.add(token);
  localBusy = true;
  updateSource();
  return token;
}
function endLocalBusy(task) {
  localBusyTasks.delete(task);
  localBusy = localBusyTasks.size > 0;
  updateSource();
}
function isLocalBusy() {
  return localBusyTasks.size > 0 || (typeof localBusy !== "undefined" && Boolean(localBusy));
}
function folderParent(path) {
  const parts = String(path || "").split(/[\\/]/).filter(Boolean);
  return parts.length > 1 ? parts[parts.length - 2] : "";
}
function localLabel(code) {
  const info = localInfo(code);
  const fallback = t("local.slot", { n: LOCAL_SOURCES.indexOf(code) + 1 });
  if (!info?.configured) return fallback;
  const name = info.name || fallback;
  const sameName = localState.libraries.filter(item => item.configured && item.name === info.name);
  if (sameName.length < 2) return name;
  const parent = folderParent(info.folder);
  return parent ? joinText([name, parent]) : name;
}
const reviewedDocusky = new Set();
function docuskyUnreviewedName(database) {
  return t("source.docusky.database_status", { database, status: t("source.docusky.unreviewed") });
}

function sourceName(code) {
  if (LOCAL_SOURCES.includes(code)) return localLabel(code);
  if (code.startsWith("docusky:")) {
    const db = code.slice("docusky:".length);
    return reviewedDocusky.has(db) ? db : docuskyUnreviewedName(db);
  }
  return t(`source.${code}`);
}
function showLocalControls() {
  const busy = isLocalBusy() || localState.busy || savingSources;
  localRows.forEach(({ code, row, title, path, detail, load, choose, remove, skipped, skippedText }) => {
    const info = localInfo(code);
    row.classList.toggle("is-hidden", !info?.configured);
    title.textContent = localLabel(code);
    path.textContent = info?.folder || t("local.unset");
    detail.textContent = info?.load_error
      ? errorText(info.load_error, { path: info.folder })
      : info?.configured
        ? info.loaded === false
          ? loadingSlots.has(code)
            ? t("sources.loading")
            : t("local.not_loaded")
          : t("local.count", {
            n: numberText(textCount(info)),
            skipped: numberText(skippedCount(info)),
          })
        : "";
    detail.classList.toggle("is-error", Boolean(info?.load_error));
    const canRetry = Boolean(
      info?.load_error
      || (info?.configured && info.loaded === false && autoLoadTried.has(code) && !loadingSlots.has(code)),
    );
    const canReload = Boolean(info?.loaded && info.folder && !info.load_error);
    load.textContent = t(loadingSlots.has(code) ? "sources.loading" : canReload ? "local.reload" : info?.load_error ? "sources.retry" : "local.load");
    load.classList.toggle("is-hidden", !canRetry && !canReload);
    load.title = t(canReload ? "local.reload_hint" : "local.load");
    load.setAttribute("aria-label", t("local.folder_action", { name: localLabel(code), action: load.textContent }));
    load.disabled = busy || loadingSlots.has(code);
    choose.textContent = t(info?.folder ? "local.change" : "library.open");
    choose.setAttribute("aria-label", t("local.folder_action", { name: localLabel(code), action: choose.textContent }));
    choose.disabled = busy;
    remove.disabled = busy || loadingSlots.has(code);
    const skippedCountValue = skippedCount(info);
    const files = (info?.skipped || []).slice(0, 5);
    const issue = JSON.stringify([info?.folder, skippedCountValue, files]);
    skipped.classList.toggle("is-hidden", !skippedCountValue);
    if (skippedCountValue && skipped.dataset.issue !== issue) skipped.open = true;
    skipped.dataset.issue = issue;
    skippedText.textContent = skippedCountValue
      ? t("library.skipped", {
        n: numberText(skippedCountValue),
        files: files.join(", ") + (skippedCountValue > 5 ? " …" : ""),
      }, skippedCountValue)
      : "";
  });
  const add = document.getElementById("add-local-folder");
  add.classList.toggle("is-hidden", !LOCAL_SOURCES.some(code => !localInfo(code)?.configured));
  add.disabled = busy;
  document.getElementById("local-empty").classList.toggle(
    "is-hidden",
    LOCAL_SOURCES.some(code => localInfo(code)?.configured),
  );
  const target = document.getElementById("local-import-target");
  const options = localState.libraries
    .filter(item => item.configured && !item.load_error)
    .map(item => new Option(sourceName(item.id), item.id));
  if (!options.some(option => option.value === localState.active)) {
    const info = localInfo(localState.active);
    const placeholder = new Option(
      info?.configured
        ? t("local.target_unreadable", { name: sourceName(localState.active) })
        : t("local.unset"),
      localState.active,
    );
    placeholder.disabled = true;
    options.unshift(placeholder);
  }
  target.replaceChildren(...options);
  target.value = localState.active;
  target.disabled = busy;
  const importSummaryName = document.getElementById("sources-import-target-name");
  if (importSummaryName) {
    const optionsList = target.options ? Array.from(target.options) : (target.children || []);
    const selectedOption = (target.selectedIndex >= 0 && target.options ? target.options[target.selectedIndex] : null)
      || optionsList.find(opt => opt.value === target.value)
      || optionsList[0];
    importSummaryName.textContent = selectedOption ? (selectedOption.text || selectedOption.textContent || "") : t("local.unset");
  }
  ["ctp-open", "release-open"].forEach(id => {
    const button = document.getElementById(id);
    if (button) button.disabled = busy;
  });
  document.querySelectorAll("[data-external-provider]").forEach(button => {
    button.disabled = busy;
  });
}
async function autoLoadSavedSlots() {
  if (!localState.libraries.length) return;
  for (const info of [...localState.libraries]) {
    if (!info.configured || info.loaded || info.load_error || autoLoadTried.has(info.id)) continue;
    await loadLocalSlot(info.id, { auto: true });
  }
}
const removeDialog = document.getElementById("remove-dialog");
let pendingRemove = "";
function askRemoveLocal(code) {
  pendingRemove = code;
  document.getElementById("remove-message").textContent = t(
    "sources.remove_confirm_named",
    { name: localLabel(code) },
  );
  removeDialog.showModal();
}
document.getElementById("remove-confirm").addEventListener("click", async () => {
  const code = pendingRemove;
  pendingRemove = "";
  removeDialog.close();
  // The removed row held focus, so native dialog restoration has nowhere to
  // land. Move to the view heading only after a successful removal; a failed
  // removal leaves the row and its focus alone.
  if (await removeLocal(code)) {
    requestAnimationFrame(() => document.getElementById("sources-title").focus());
  }
});
removeDialog.addEventListener("close", () => { pendingRemove = ""; });
async function removeLocal(code) {
  const task = beginLocalBusy();
  try {
    const answer = await api().remove_local(code);
    if (answer.error) { localError(answer); return false; }
    localState = answer;
    autoLoadTried.delete(code);
    loadingSlots.delete(code);
    library = await api().library();
    updateSource();
    clearResults();
    refreshHistoryAvailability();
    return true;
  } catch { localError({ error: "network" }); return false; }
  finally { endLocalBusy(task); }
}
async function ensureTargetFolder(statusId = "status") {
  if (activeLocalReady()) return true;
  const task = beginLocalBusy();
  const status = document.getElementById(statusId);
  if (status) status.textContent = "";
  try {
    const answer = await api().choose_folder("");
    if (answer.cancelled) {
      if (status) status.textContent = t("error.folder_not_chosen");
      return false;
    }
    if (answer.error) { localError(answer, statusId); return false; }
    await acceptLibrary(answer);
    const box = localRows.find(row => row.code === localState.active)?.box;
    if (box && sources().length < MAX_SOURCES) box.checked = true;
    clearResults();
    await saveSources();
    return true;
  } catch {
    localError({ error: "network" }, statusId);
    return false;
  } finally {
    endLocalBusy(task);
  }
}
async function acceptLibrary(answer) {
  library = answer;
  try { localState = await api().local_libraries(); } catch {}
  showLibrary(); updateSource();
  refreshHistoryAvailability();
}
async function refreshFailedImport(error) {
  if (!["load_failed", "preferences_write_failed"].includes(error)) return;
  try { localState = await api().local_libraries(); } catch {}
  clearResults();
  updateSource();
}
function localError(answer, statusId = "local-status") {
  const status = document.getElementById(statusId);
  status.textContent = errorText(answer.error, answer);
  const section = status.closest("details");
  if (section) section.open = true;
  status.scrollIntoView({ block: "nearest" });
}
function settingsError(answer) {
  const status = document.getElementById("settings-status");
  status.textContent = errorText(answer.error, answer);
}
async function saveSources() {
  // Selects stay enabled during a save; their change runs once after it.
  if (savingSources) { sourcesSaveQueued = true; return; }
  savingSources = true; updateSource();
  try {
    const answer = await api().set_sources(sources(), {
      historydb_site: historydbSite,
      nahf_item: nahfItem,
      ships_database: shipsDatabase,
      kyudb_collection: kyudbCollection,
      sinoryukyu_collection: sinoryukyuCollection,
      ryuoki_collection: ryuokiCollection,
      sinicacorp_collection: sinicacorpCollection,
    });
    if (answer.error) { localError(answer); restoreSources(); }
    else localState.selected = answer.sources;
  } catch { localError({ error: "network" }); restoreSources(); }
  finally {
    savingSources = false; updateSource();
    if (sourcesSaveQueued) { sourcesSaveQueued = false; await saveSources(); }
  }
}
function restoreSources() {
  const saved = localState.selected.find(code => code.startsWith("docusky:"));
  if (saved) {
    const db = saved.slice("docusky:".length);
    if (![...docuskySelect.options].some(option => option.value === saved)) {
      docuskyOption(saved, db, reviewedDocusky.has(db));
    }
    docuskySelect.value = saved;
    docuskyBox.value = saved;
  }
  allSourceBoxes().forEach(box => { box.checked = localState.selected.includes(box.value); });
  docuskyProfiles.classList.toggle("is-hidden", !docuskyBox.checked);
  // Checking the box here fires no change event, so the database list is asked
  // for now; otherwise the dropdown keeps only the reviewed database until the
  // researcher toggles the chip.
  if (docuskyBox.checked && !docuskyCatalogLoaded) {
    docuskyCatalogLoaded = true;
    loadDocuskyDatabases();
  }
}
async function chooseLocalFolder(code = "", statusId = "local-status") {
  const task = beginLocalBusy();
  document.getElementById(statusId).textContent = "";
  try {
    const answer = await api().choose_folder(code);
    if (answer.cancelled) return;
    if (answer.error) { localError(answer, statusId); return; }
    await acceptLibrary(answer);
    const box = localRows.find(row => row.code === localState.active)?.box;
    if (box && sources().length < MAX_SOURCES) box.checked = true;
    clearResults(); await saveSources();
  } catch { localError({ error: "network" }, statusId); }
  finally { endLocalBusy(task); }
}
async function loadLocalSlot(code, { auto = false } = {}) {
  if (loadingSlots.has(code)) return;
  const info = localInfo(code);
  const reload = !auto && info?.loaded && info.folder && !info.load_error;
  autoLoadTried.add(code);
  if (!auto) autoLoadTried.delete(code);
  loadingSlots.add(code);
  const task = beginLocalBusy();
  document.getElementById("local-status").textContent = "";
  try {
    const answer = reload ? await api().reload_local(code) : await api().load_local(code);
    if (answer.error) {
      localError(answer);
      try { localState = await api().local_libraries(); } catch {}
    } else {
      localState = answer;
      if (code === answer.active) library = await api().library();
      // A slot that had not loaded cannot be among the shown panels, so an
      // automatic load clears only results that came from this slot.
      const hadResults = lastAnswers.length > 0;
      if (!auto || lastAnswers.some(entry => entry.source === code)) clearResults();
      if (reload) {
        document.getElementById("local-status").textContent = t(
          hadResults ? "local.reloaded_cleared" : "local.reloaded", { name: localLabel(code) });
      }
      // A saved slot that finishes loading can make the selection usable; the
      // reason shown for an earlier submit must not outlive it.
      syncSourceChoiceReason();
    }
  } catch { localError({ error: "network" }); }
  finally {
    loadingSlots.delete(code);
    endLocalBusy(task);
  }
}
function showLibrary() {
  showLocalControls();
  updateWelcome();
}

document.getElementById("local-import-target").addEventListener("change", async event => {
  if (isLocalBusy()) return;
  const code = event.target.value;
  const task = beginLocalBusy();
  document.getElementById("settings-status").textContent = "";
  try {
    const answer = await api().activate_local(code);
    if (answer.error) {
      settingsError(answer);
      try { localState = await api().local_libraries(); } catch {}
      return;
    }
    await acceptLibrary(answer);
  } catch { settingsError({ error: "network" }); }
  finally { endLocalBusy(task); }
});

const localImportTarget = document.getElementById("local-import-target");
const openTargetFolderChooser = event => {
  const hasConfigured = localState.libraries.some(item => item.configured && !item.load_error);
  if (!hasConfigured && !isLocalBusy()) {
    if (event) event.preventDefault();
    chooseLocalFolder("", "settings-status");
  }
};
localImportTarget.addEventListener("pointerdown", event => {
  const hasConfigured = localState.libraries.some(item => item.configured && !item.load_error);
  if (!hasConfigured) {
    event.preventDefault();
    openTargetFolderChooser(event);
  }
});
localImportTarget.addEventListener("click", event => {
  const hasConfigured = localState.libraries.some(item => item.configured && !item.load_error);
  if (!hasConfigured) {
    event.preventDefault();
    openTargetFolderChooser(event);
  }
});
localImportTarget.addEventListener("keydown", event => {
  const hasConfigured = localState.libraries.some(item => item.configured && !item.load_error);
  if (!hasConfigured && (event.key === "Enter" || event.key === " " || event.key === "ArrowDown")) {
    event.preventDefault();
    openTargetFolderChooser(event);
  }
});

// Import a supplied CTP address through cpe.ctp.adapter and search the saved text
// locally. A missing key does not block requests; the provider decides access.
const ctpDialog = document.getElementById("ctp-dialog");
async function showCtpKeyState({ reannounce = false } = {}) {
  const stateEl = document.getElementById("ctp-key-state");
  const status = document.getElementById("ctp-status");
  try {
    const isSet = await api().ctp_key_set();
    setLiveStatusText(stateEl, t(isSet ? "ctp.key.stored" : "ctp.key.missing"), { reannounce: reannounce && isSet });
  } catch {
    setLiveStatusText(stateEl, t("ctp.key.missing"));
    if (status) {
      status.classList.add("is-error");
      status.textContent = t("error.network");
    }
  }
}
document.getElementById("ctp-open").addEventListener("click", async () => {
  const status = document.getElementById("ctp-status");
  status.classList.remove("is-error");
  status.textContent = "";
  ctpDialog.showModal();
  document.getElementById("ctp-url").focus();
  try {
    await showCtpKeyState();
  } catch {
    status.classList.add("is-error");
    status.textContent = t("error.network");
  }
});
// A single Enter key inside these non-form address fields runs the same action as
// the visible button. IME composition, held keys and disabled buttons stay inert.
function activateOnEnter(inputId, buttonId) {
  const input = document.getElementById(inputId);
  const button = document.getElementById(buttonId);
  if (!input || !button) return;
  input.addEventListener("keydown", event => {
    if (event.key !== "Enter" || event.isComposing || event.keyCode === 229 || event.repeat) return;
    event.preventDefault();
    button.click();
  });
}
activateOnEnter("ctp-url", "ctp-import");
activateOnEnter("external-address", "external-fetch");

document.getElementById("ctp-key-save").addEventListener("click", async () => {
  const input = document.getElementById("ctp-key");
  const status = document.getElementById("ctp-status");
  status.classList.remove("is-error");
  status.textContent = "";
  try {
    const saved = await api().save_ctp_key(input.value);
    if (!saved) {
      status.classList.add("is-error");
      status.textContent = t("error.preferences_write_failed");
      return;
    }
    input.value = "";
    await showCtpKeyState({ reannounce: true });
  } catch {
    status.classList.add("is-error");
    status.textContent = t("error.network");
  }
});
let ctpBusy = false;
function ctpDoneText(imported) {
  return t("ctp.done", numberVars(imported, "chapters"), imported.chapters);
}
ctpDialog.addEventListener("cancel", event => { if (ctpBusy) event.preventDefault(); });
document.getElementById("ctp-import").addEventListener("click", async () => {
  if (!await ensureTargetFolder("ctp-status")) return;
  const status = document.getElementById("ctp-status");
  const button = document.getElementById("ctp-import");
  const close = ctpDialog.querySelector(".dialog-close");
  ctpBusy = true;
  const task = beginLocalBusy();
  button.disabled = true;
  close.disabled = true;
  ctpDialog.setAttribute("aria-busy", "true");
  status.classList.remove("is-error");
  status.textContent = t("ctp.working");
  try {
    const answer = await api().import_ctp(document.getElementById("ctp-url").value);
    if (answer.error) {
      status.classList.add("is-error");
      status.textContent = errorText(answer.error, answer);
    } else {
      if (answer.library?.error) {
        await refreshFailedImport(answer.library.error);
        status.classList.add("is-error");
        status.textContent = joinSentences([ctpDoneText(answer.imported), t("import.reload_failed"), errorText(answer.library.error, answer.library)]);
      } else if (answer.library) {
        status.textContent = ctpDoneText(answer.imported);
        await acceptLibrary(answer.library);
        clearResults();
      }
    }
  } catch {
    status.classList.add("is-error");
    status.textContent = t("error.network");
  } finally {
    ctpBusy = false;
    endLocalBusy(task);
    button.disabled = false;
    close.disabled = false;
    ctpDialog.removeAttribute("aria-busy");
  }
});

// Preview tokens identify downloaded text; job IDs identify cancellable work.
function setLiveStatusText(el, nextText, { reannounce = false, defer = false } = {}) {
  if (!el) return;
  const text = String(nextText ?? "");
  const seq = (el._liveStatusSeq || 0) + 1;
  el._liveStatusSeq = seq;
  const applyText = () => {
    if (el._liveStatusSeq !== seq) return;
    if (el.dataset) delete el.dataset.livePending;
    if (!reannounce) {
      if (el.textContent !== text) el.textContent = text;
      return;
    }
    if (el.textContent === text && text) {
      el.textContent = "";
      if (typeof requestAnimationFrame === "function") {
        requestAnimationFrame(() => {
          if (el._liveStatusSeq === seq) el.textContent = text;
        });
      } else {
        el.textContent = text;
      }
    } else {
      el.textContent = text;
    }
  };
  if (defer && text && typeof requestAnimationFrame === "function") {
    if (el.dataset) el.dataset.livePending = "1";
    requestAnimationFrame(applyText);
  } else {
    applyText();
  }
}
function handoffDisabledControlFocus(control, willDisable, ...fallbacks) {
  if (!control || !willDisable || document.activeElement !== control) return;
  for (const target of fallbacks) {
    if (target && !target.disabled && !target.classList?.contains?.("is-hidden")) {
      target.focus?.({ preventScroll: true });
      return;
    }
  }
}
const externalDialog = document.getElementById("external-dialog");
const external = { token: "", selected: new Set(), units: [], report: false, busy: false, saved: false, view: 0, job: "", cancelling: false };
const riseState = {
  booksPage: 1,
  booksTotalPages: 1,
  booksTotal: 0,
  books: [],
  selectedBook: "",
  sections: [],
  selectedSection: "",
  range: 1,
  totalUnits: null,
  totalRanges: 1,
  loadingBooks: false,
  loadingSections: false,
  booksReqId: 0,
  sectionsReqId: 0,
  alert: "",
};
let riseRetryAction = null;
function showRiseError(answer, retryCallback) {
  const stateEl = document.getElementById("external-rise-state");
  const errEl = document.getElementById("external-rise-error");
  const retryBtn = document.getElementById("external-rise-retry");
  if (!stateEl || !errEl) return;
  if (retryBtn) {
    retryBtn.classList.remove("is-hidden");
    riseRetryAction = retryCallback;
  }
  stateEl.classList.remove("is-inactive");
  const msg = errorText(answer.error, answer);
  if (typeof setLiveStatusText === "function") setLiveStatusText(errEl, msg, { reannounce: Boolean(msg) });
  else errEl.textContent = msg;
  riseState.alert = "error";
}
function showRiseEmpty(i18nKey) {
  const stateEl = document.getElementById("external-rise-state");
  const errEl = document.getElementById("external-rise-error");
  const retryBtn = document.getElementById("external-rise-retry");
  if (!stateEl || !errEl) return;
  if (retryBtn) retryBtn.classList.add("is-hidden");
  stateEl.classList.remove("is-inactive");
  const msg = t(i18nKey);
  if (typeof setLiveStatusText === "function") setLiveStatusText(errEl, msg, { reannounce: Boolean(msg) });
  else errEl.textContent = msg;
  const status = document.getElementById("external-status");
  if (status) {
    status.classList.remove("is-error");
    status.textContent = "";
  }
  riseState.alert = "empty";
  riseRetryAction = null;
}
function hideRiseError() {
  const stateEl = document.getElementById("external-rise-state");
  const errEl = document.getElementById("external-rise-error");
  if (stateEl) stateEl.classList.add("is-inactive");
  // A successful retry must not leave the previous message in the hidden
  // error element; the next failure sets its own text via showRiseError.
  if (errEl) {
    if (typeof setLiveStatusText === "function") setLiveStatusText(errEl, "");
    else errEl.textContent = "";
  }
  const status = document.getElementById("external-status");
  if (status) {
    status.classList.remove("is-error");
    status.textContent = "";
  }
  riseState.alert = "";
  riseRetryAction = null;
}
function riseBooksPageText() {
  return t("external.rise.books_page", {
    page: numberText(riseState.booksPage),
    pages: numberText(riseState.booksTotalPages),
    total: numberText(riseState.booksTotal),
  }, riseState.booksTotal);
}
function syncRiseAddress() {
  const address = document.getElementById("external-address");
  if (riseState.selectedBook && riseState.selectedSection) {
    address.value = `${riseState.selectedBook}/${riseState.selectedSection}/${riseState.range}`;
  } else {
    address.value = "";
  }
  const prevBtn = document.getElementById("external-rise-range-prev");
  const nextBtn = document.getElementById("external-rise-range-next");
  const secSelect = document.getElementById("external-rise-section");
  const label = document.getElementById("external-rise-range-label");
  const prevDisabled = external.busy || riseState.range <= 1;
  const nextDisabled = external.busy || riseState.totalUnits === null || riseState.range >= riseState.totalRanges;
  handoffDisabledControlFocus(prevBtn, prevDisabled, !nextDisabled ? nextBtn : null, secSelect);
  handoffDisabledControlFocus(nextBtn, nextDisabled, !prevDisabled ? prevBtn : null, secSelect);
  if (prevBtn) prevBtn.disabled = prevDisabled;
  if (nextBtn) nextBtn.disabled = nextDisabled;
  setLiveStatusText(
    label,
    riseState.totalUnits !== null
      ? t("external.rise.range_display_total", {
        range: numberText(riseState.range),
        total: numberText(riseState.totalRanges),
      })
      : t("external.rise.range_display", { range: numberText(riseState.range) }),
  );
  updateExternal();
}
async function loadRiseBooks(page = 1) {
  const reqId = ++riseState.booksReqId;
  riseState.sectionsReqId++;
  riseState.loadingSections = false;
  clearExternalPreview();
  riseState.loadingBooks = true;
  riseState.booksPage = page;
  riseState.books = [];
  riseState.selectedBook = "";
  riseState.sections = [];
  riseState.selectedSection = "";
  riseState.range = 1;
  riseState.totalUnits = null;
  riseState.totalRanges = 1;
  syncRiseAddress();
  hideRiseError();
  const bookSelect = document.getElementById("external-rise-book");
  const prevBtn = document.getElementById("external-rise-book-prev");
  const nextBtn = document.getElementById("external-rise-book-next");
  const pageLabel = document.getElementById("external-rise-book-page");
  if (bookSelect) {
    bookSelect.disabled = true;
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = t("external.rise.books_loading");
    bookSelect.replaceChildren(opt);
  }
  handoffDisabledControlFocus(prevBtn, true, bookSelect);
  handoffDisabledControlFocus(nextBtn, true, bookSelect);
  if (prevBtn) prevBtn.disabled = true;
  if (nextBtn) nextBtn.disabled = true;
  setLiveStatusText(pageLabel, "");
  updateExternal();
  try {
    const res = await api().rise_books(page);
    if (reqId !== riseState.booksReqId) return;
    riseState.loadingBooks = false;
    if (res.error) {
      externalError(res);
      if (bookSelect) bookSelect.replaceChildren();
      showRiseError(res, () => loadRiseBooks(page));
      updateExternal();
      return;
    }
    hideRiseError();
    riseState.books = res.books || [];
    riseState.booksPage = res.page || page;
    riseState.booksTotal = res.total || 0;
    const perPage = res.per_page || 50;
    riseState.booksTotalPages = Math.max(1, Math.ceil(riseState.booksTotal / perPage));
    if (bookSelect) {
      bookSelect.replaceChildren(...riseState.books.map(b => {
        const opt = document.createElement("option");
        opt.value = b.uuid;
        opt.textContent = b.name;
        return opt;
      }));
    }
    setLiveStatusText(pageLabel, riseBooksPageText());
    if (riseState.books.length > 0) {
      riseState.selectedBook = riseState.books[0].uuid;
      if (bookSelect) bookSelect.value = riseState.selectedBook;
      await loadRiseSections(riseState.selectedBook);
    } else {
      riseState.selectedBook = "";
      riseState.sections = [];
      riseState.selectedSection = "";
      const secSelect = document.getElementById("external-rise-section");
      if (secSelect) secSelect.replaceChildren();
      showRiseEmpty("external.rise.empty_books");
      syncRiseAddress();
    }
  } catch {
    if (reqId !== riseState.booksReqId) return;
    riseState.loadingBooks = false;
    if (bookSelect) bookSelect.replaceChildren();
    externalError({ error: "external_network" });
    showRiseError({ error: "external_network" }, () => loadRiseBooks(page));
  } finally {
    if (reqId === riseState.booksReqId) {
      updateExternal();
    }
  }
}
async function loadRiseSections(bookUuid) {
  const reqId = ++riseState.sectionsReqId;
  clearExternalPreview();
  riseState.loadingSections = true;
  riseState.selectedBook = bookUuid;
  riseState.sections = [];
  riseState.selectedSection = "";
  riseState.range = 1;
  riseState.totalUnits = null;
  riseState.totalRanges = 1;
  syncRiseAddress();
  hideRiseError();
  const sectionSelect = document.getElementById("external-rise-section");
  if (sectionSelect) {
    sectionSelect.disabled = true;
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = t("external.rise.sections_loading");
    sectionSelect.replaceChildren(opt);
  }
  updateExternal();
  try {
    const res = await api().rise_sections(bookUuid);
    if (reqId !== riseState.sectionsReqId) return;
    riseState.loadingSections = false;
    if (res.error) {
      externalError(res);
      riseState.sections = [];
      riseState.selectedSection = "";
      if (sectionSelect) sectionSelect.replaceChildren();
      showRiseError(res, () => loadRiseSections(bookUuid));
      syncRiseAddress();
      updateExternal();
      return;
    }
    hideRiseError();
    riseState.sections = res.sections || [];
    if (sectionSelect) {
      sectionSelect.replaceChildren(...riseState.sections.map(s => {
        const opt = document.createElement("option");
        opt.value = s.uuid;
        opt.textContent = s.name;
        return opt;
      }));
    }
    if (riseState.sections.length > 0) {
      riseState.selectedSection = riseState.sections[0].uuid;
      if (sectionSelect) sectionSelect.value = riseState.selectedSection;
    } else {
      riseState.selectedSection = "";
      showRiseEmpty("external.rise.empty_sections");
    }
    syncRiseAddress();
  } catch {
    if (reqId !== riseState.sectionsReqId) return;
    riseState.loadingSections = false;
    riseState.sections = [];
    riseState.selectedSection = "";
    if (sectionSelect) sectionSelect.replaceChildren();
    syncRiseAddress();
    externalError({ error: "external_network" });
    showRiseError({ error: "external_network" }, () => loadRiseSections(bookUuid));
  } finally {
    if (reqId === riseState.sectionsReqId) {
      updateExternal();
    }
  }
}
const EXTERNAL_PROVIDERS = {
  gutenberg: {
    title: "external.gutenberg", help: "external.gutenberg.help", evidence: "external.gutenberg.evidence",
    url: "https://www.gutenberg.org/ebooks/", link: "external.find_gutenberg",
  },
  ndl: {
    title: "external.ndl", help: "external.ndl.help", evidence: "external.evidence",
    url: "https://dl.ndl.go.jp/search/", link: "external.find_ndl",
  },
  cbeta: { title: "external.cbeta", help: "external.help", evidence: "external.offline.evidence", file: true },
  dunhuang: {
    title: "external.dunhuang", help: "external.dunhuang.help", evidence: "external.dunhuang.evidence",
    url: "https://zenodo.org/records/1133490", link: "external.find_dunhuang", file: true,
  },
  dmct: {
    title: "external.dmct", help: "external.dmct.help", evidence: "external.dmct.evidence",
    url: "https://database-of-medieval-chinese-texts.be/", link: "external.find_dmct", file: true,
  },
  "shijing-net": {
    title: "external.shijing_net", help: "external.shijing_net.help", evidence: "external.shijing_net.evidence",
    url: "https://gitlab.huma-num.fr/chi-know-po/shijing-net", link: "external.find_shijing_net", file: true,
  },
  "nikh-partial": { title: "external.nikh", help: "external.help", evidence: "external.offline.evidence", file: true },
  rise: { title: "external.rise", help: "external.rise.help", evidence: "external.rise.evidence" },
};
function updateExternal() {
  externalDialog.setAttribute("aria-busy", String(external.busy));
  const provider = document.getElementById("external-provider").value;
  const offlineFile = document.getElementById("external-file-name");
  const offline = Boolean(EXTERNAL_PROVIDERS[provider]?.file);
  const rise = provider === "rise";
  setLiveStatusText(offlineFile, offline ? document.getElementById("external-address").value : "");
  externalDialog.querySelector(".dialog-close").disabled = external.busy;
  document.getElementById("external-selection").classList.toggle("is-hidden", !external.units.length);
  setLiveStatusText(document.getElementById("external-selected"), t("external.selected", { n: numberText(external.selected.size) }, external.selected.size));
  document.getElementById("external-include").checked = external.selected.has(document.getElementById("external-unit").value);
  const fetchBtn = document.getElementById("external-fetch");
  const importBtn = document.getElementById("external-import");
  const hasPreview = Boolean(external.token) && external.units.length > 0;
  importBtn.disabled = external.busy || !hasPreview || !external.selected.size
    || !document.getElementById("external-reviewed").checked || !document.getElementById("external-edition").value.trim();
  ["external-fetch", "external-provider", "external-address", "external-unit", "external-include", "external-all", "external-reviewed", "external-edition", "external-from", "external-to", "external-range-select", "external-file", "external-revision"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = external.busy;
  });
  ["external-unit", "external-include", "external-all", "external-reviewed"].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.disabled = external.busy || !external.units.length;
  });
  if (rise) {
    const bookSelect = document.getElementById("external-rise-book");
    const bookPrev = document.getElementById("external-rise-book-prev");
    const bookNext = document.getElementById("external-rise-book-next");
    const secSelect = document.getElementById("external-rise-section");
    const rangePrev = document.getElementById("external-rise-range-prev");
    const rangeNext = document.getElementById("external-rise-range-next");
    const bookPrevDisabled = external.busy || riseState.loadingBooks || riseState.booksPage <= 1;
    const bookNextDisabled = external.busy || riseState.loadingBooks || riseState.booksPage >= riseState.booksTotalPages;
    handoffDisabledControlFocus(bookPrev, bookPrevDisabled, !bookNextDisabled ? bookNext : null, bookSelect);
    handoffDisabledControlFocus(bookNext, bookNextDisabled, !bookPrevDisabled ? bookPrev : null, bookSelect);
    if (bookSelect) bookSelect.disabled = external.busy || riseState.loadingBooks;
    // The list is disabled while the dialog opens and cannot take the focus.
    // It takes it once it has books, unless the reader has moved on.
    if (riseState.openingFocus && bookSelect && !bookSelect.disabled && riseState.books.length) {
      if (document.activeElement === riseState.openingFocus) bookSelect.focus();
      riseState.openingFocus = null;
    }
    if (bookPrev) bookPrev.disabled = bookPrevDisabled;
    if (bookNext) bookNext.disabled = bookNextDisabled;
    if (secSelect) secSelect.disabled = external.busy || riseState.loadingSections || !riseState.sections.length;
    if (rangePrev) rangePrev.disabled = external.busy || riseState.range <= 1;
    if (rangeNext) rangeNext.disabled = external.busy || riseState.totalUnits === null || riseState.range >= riseState.totalRanges;
    fetchBtn.disabled = external.busy || riseState.loadingBooks || riseState.loadingSections || !riseState.selectedSection;
  }
  document.getElementById("external-report").disabled = external.busy || !external.token;
  document.getElementById("external-report").classList.toggle("is-hidden", !external.report);
  document.getElementById("external-cancel").classList.toggle("is-hidden", !external.job);
  document.getElementById("external-cancel").disabled = external.cancelling;
  document.getElementById("external-progress").classList.toggle("is-hidden", !external.job);
  const hasAddress = Boolean(document.getElementById("external-address").value.trim());
  const needsFile = offline && !hasAddress;
  // Preview stays available for another selection. A report with only
  // excluded units has no text to save.
  const fileBtn = document.getElementById("external-file");
  for (const [button, primary] of [[fileBtn, needsFile], [fetchBtn, !needsFile && !hasPreview]]) {
    button.classList.toggle("go", primary);
    button.classList.toggle("open", !primary);
  }
  importBtn.textContent = t(offline ? "external.import" : "external.download");
  importBtn.classList.toggle("is-hidden", !hasPreview);
  // Fetch stays disabled while its required input is missing, with the reason
  // spelled out in the next-step line below instead of color alone. CBETA
  // also needs a valid 40 lowercase-hex release code.
  if (!rise && !external.busy) {
    if (!hasAddress) fetchBtn.disabled = true;
    // Same 40 lowercase-hex rule the backend enforces; anything else would
    // fail with external_revision after the wait.
    if (provider === "cbeta" && !/^[a-f0-9]{40}$/.test(document.getElementById("external-revision").value.trim())) fetchBtn.disabled = true;
  }
  updateExternalNextStep({ provider, offline, rise, hasPreview });
}
function updateExternalNextStep({ provider, offline, rise, hasPreview }) {
  const next = document.getElementById("external-next-step");
  if (!next) return;
  // The rise block reports its own errors and empty states; do not talk over it.
  if (rise && riseState.alert) { next.textContent = ""; return; }
  // Saving uses up the preview; its result is the last word on this selection.
  if (external.busy || external.saved) { next.textContent = ""; return; }
  if (rise) {
    if (riseState.loadingBooks || riseState.loadingSections || !riseState.selectedSection) {
      next.textContent = t("external.next_rise");
      return;
    }
  } else if (!document.getElementById("external-address").value.trim()) {
    next.textContent = t(offline ? "external.next_file" : "external.next_address");
    return;
  }
  if (provider === "cbeta" && !/^[a-f0-9]{40}$/.test(document.getElementById("external-revision").value.trim())) {
    next.textContent = t("external.next_revision");
    return;
  }
  if (!external.token) {
    next.textContent = t(offline ? "external.next_check" : "external.next_preview");
    return;
  }
  if (!hasPreview) { next.textContent = t("external.next_excluded"); return; }
  if (!external.selected.size) { next.textContent = t("external.next_select"); return; }
  if (!document.getElementById("external-edition").value.trim()) { next.textContent = t("external.next_edition"); return; }
  if (!document.getElementById("external-reviewed").checked) { next.textContent = t("external.next_review"); return; }
  const action = t(offline ? "external.import" : "external.download");
  const folder = importTargetName();
  next.textContent = folder
    ? t("external.next_ready", { folder, action })
    : t("external.next_ready_nofolder", { action });
}
function importTargetName() {
  const target = document.getElementById("local-import-target");
  if (!target || !target.value) return "";
  const options = target.options || [];
  const option = options[target.selectedIndex >= 0 ? target.selectedIndex : 0];
  if (!option || option.disabled) return "";
  return option.text || option.textContent || "";
}
function updateExternalProvider() {
  const provider = document.getElementById("external-provider").value;
  const profile = EXTERNAL_PROVIDERS[provider] || EXTERNAL_PROVIDERS.gutenberg;
  const offline = Boolean(profile.file);
  const ndl = provider === "ndl";
  const rise = provider === "rise";
  const address = document.getElementById("external-address");
  const addressField = document.getElementById("external-address-field");
  const fileField = document.getElementById("external-file-field");
  const riseFields = document.getElementById("external-rise-fields");
  document.getElementById("external-address-label").textContent = t(
    ndl ? "external.ndl.address" : "external.gutenberg.address",
  );
  address.placeholder = t(ndl ? "external.ndl.placeholder" : "external.gutenberg.placeholder");
  addressField.classList.toggle("is-hidden", offline || rise);
  fileField.classList.toggle("is-hidden", !offline);
  if (riseFields) riseFields.classList.toggle("is-hidden", !rise);
  document.getElementById("external-find").classList.toggle("is-hidden", !profile.url);
  const findLink = document.getElementById("external-find-link");
  if (findLink) {
    findLink.href = profile.url || "#";
    findLink.textContent = profile.link ? t(profile.link) : "";
  }
  document.getElementById("external-fetch").textContent = t(
    offline ? "external.read_file" : "external.fetch",
  );
  document.getElementById("external-help").textContent = t(profile.help);
  document.getElementById("external-offline-help").classList.toggle("is-hidden", !offline || provider === "dunhuang" || provider === "dmct" || provider === "shijing-net");
  document.getElementById("external-revision-field").classList.toggle("is-hidden", provider !== "cbeta");
  document.getElementById("external-revision-help").classList.toggle("is-hidden", provider !== "cbeta");
  const revisionFind = document.getElementById("external-revision-find");
  if (revisionFind) revisionFind.classList.toggle("is-hidden", provider !== "cbeta");
  address.readOnly = offline || rise;
  document.getElementById("external-evidence").textContent = t(profile.evidence);
  if (rise && (externalDialog.open || externalDialog.open === undefined)) {
    if (!riseState.books.length && !riseState.loadingBooks) {
      loadRiseBooks(1);
    } else if (!riseState.selectedBook || !riseState.sections.length || !riseState.selectedSection) {
      if (!riseState.loadingSections) {
        if (!riseState.selectedBook && riseState.books.length) {
          riseState.selectedBook = riseState.books[0].uuid;
          const bookSelect = document.getElementById("external-rise-book");
          if (bookSelect) bookSelect.value = riseState.selectedBook;
        }
        if (riseState.selectedBook) {
          loadRiseSections(riseState.selectedBook);
        }
      }
    } else {
      syncRiseAddress();
      if (riseState.booksTotal > 0) {
        setLiveStatusText(document.getElementById("external-rise-book-page"), riseBooksPageText());
      }
    }
  }
}
function externalExclusionSummary(details) {
  const count = (details.excluded || []).length;
  const key = (details.layer === "witness_fragments" || details.layer === "commentary_layers")
    ? "external.dunhuang.excluded"
    : "external.excluded";
  return t(key, { n: numberText(count) }, count);
}
function showExternalExclusions(details = {}) {
  const excluded = details.excluded || [];
  // Repeated glyph omissions may fill many screens before the first fragment.
  const omissions = document.getElementById("external-omissions");
  omissions.classList.toggle("is-hidden", !excluded.length);
  const grouped = details.layer === "witness_fragments" || details.layer === "commentary_layers";
  omissions.open = !grouped || excluded.length <= 3;
  document.getElementById("external-excluded-summary").textContent = details.policy ? externalExclusionSummary(details) : "";
  const reasons = { inline_apparatus_or_note: "external.skip.inline", unsupported_inline: "external.skip.unsupported", nonprose_or_unsupported_container: "external.skip.container", text_outside_units: "external.skip.unstructured", text_outside_paragraphs: "external.skip.unstructured", original_note_structure: "external.skip.note", mixed_script_or_placeholder_review: "external.skip.mixed", new_character_text: "external.skip.glyph", new_character_title: "external.skip.glyph", new_character_date: "external.skip.glyph", unresolved_glyph: "external.skip.unresolved_glyph", back_matter_unreviewed: "external.skip.back" };
  document.getElementById("external-excluded").replaceChildren(...excluded.map(item => {
    const li = document.createElement("li");
    const tags = grouped ? Object.keys(item.children || {}) : [];
    li.textContent = joinText([item.id, t(reasons[item.reason] || "external.skip.unsupported"), ...tags]);
    return li;
  }));
  const availability = document.getElementById("external-availability");
  availability.value = details.availability || "";
  availability.classList.toggle("is-hidden", !details.availability);
}
function externalError(answer) {
  const status = document.getElementById("external-status");
  status.classList.add("is-error");
  status.textContent = errorText(answer.error, answer);
}
function clearExternalPreview() {
  const oldToken = external.token;
  external.token = ""; external.saved = false; external.selected.clear(); external.units = []; external.report = false; external.view++;
  document.getElementById("external-preview").classList.add("is-hidden");
  document.getElementById("external-text").value = "";
  const cov = document.getElementById("external-coverage");
  if (cov) cov.textContent = "";
  const sourceLink = document.getElementById("external-source");
  sourceLink.removeAttribute("href");
  sourceLink.classList.add("is-hidden");
  document.getElementById("external-reviewed").checked = false;
  if (oldToken) api().discard_external(oldToken)?.catch?.(() => {});
  updateExternal();
}
async function showExternalUnit() {
  if (!external.units.length) return true;
  const view = ++external.view;
  const sourceLink = document.getElementById("external-source");
  document.getElementById("external-text").value = "";
  sourceLink.removeAttribute("href");
  sourceLink.classList.add("is-hidden");
  try {
    const answer = await api().external_unit(external.token, document.getElementById("external-unit").value);
    if (view !== external.view) return false;
    if (answer.error) { externalError(answer); return false; }
    document.getElementById("external-text").value = answer.text;
    const hasWebSource = typeof answer.source === "string" && /^https?:\/\//.test(answer.source);
    if (hasWebSource) sourceLink.href = answer.source;
    sourceLink.classList.toggle("is-hidden", !hasWebSource);
    const statusEl = document.getElementById("external-status");
    if (statusEl?.classList.contains("is-error")) {
      statusEl.classList.remove("is-error");
      statusEl.textContent = "";
    }
    updateExternal();
    return true;
  } catch {
    if (view !== external.view) return false;
    externalError({ error: "external_network" });
    return false;
  }
}
// #external-status is a polite live region. The <progress> bar follows every
// poll, but the status text changes only on a new phase (or cancelling) and at
// most every STATUS_REFRESH_MS otherwise, so a screen reader is not handed a new
// byte count four times a second.
const STATUS_REFRESH_MS = 5000;
async function waitExternal(job) {
  const phases = { waiting: "external.phase.waiting", requesting: "external.phase.requesting", downloading: "external.phase.downloading", parsing: "external.phase.parsing", reading: "external.phase.reading" };
  let shownKey = "", shownAt = 0;
  while (true) {
    const state = await api().external_progress(job);
    if (state.error) return state;
    if (state.done) return state.answer;
    const progress = document.getElementById("external-progress");
    if (state.total > 0) { progress.max = state.total; progress.value = state.received; }
    else progress.removeAttribute("value");
    const key = state.cancelling ? "external.cancelling" : (phases[state.phase] || "external.phase.waiting");
    const now = Date.now();
    if (key !== shownKey || now - shownAt >= STATUS_REFRESH_MS) {
      document.getElementById("external-status").textContent = t(key, { received: numberText(state.received), total: numberText(state.total), requests: numberText(state.requests) });
      shownKey = key; shownAt = now;
    }
    await new Promise(resolve => setTimeout(resolve, 250));
  }
}
let currentExternalProvider = "";
function resetExternalInputs() {
  clearExternalPreview();
  document.getElementById("external-address").value = "";
  document.getElementById("external-revision").value = "";
  setLiveStatusText(document.getElementById("external-file-name"), "");
  const status = document.getElementById("external-status");
  if (status) {
    status.textContent = "";
    status.classList.remove("is-error");
  }
  riseState.booksReqId++;
  riseState.sectionsReqId++;
  riseState.loadingBooks = false;
  riseState.loadingSections = false;
  riseState.books = [];
  riseState.sections = [];
  riseState.selectedBook = "";
  riseState.selectedSection = "";
  riseState.range = 1;
  riseState.totalUnits = null;
  riseState.totalRanges = 1;
  const bookSelect = document.getElementById("external-rise-book");
  if (bookSelect) bookSelect.replaceChildren();
  const secSelect = document.getElementById("external-rise-section");
  if (secSelect) secSelect.replaceChildren();
  setLiveStatusText(document.getElementById("external-rise-book-page"), "");
  setLiveStatusText(document.getElementById("external-rise-range-label"), "");
}
function openExternal(provider = "") {
  const select = document.getElementById("external-provider");
  const field = document.getElementById("external-provider-field");
  const target = provider || select.value;
  if (!currentExternalProvider) {
    currentExternalProvider = target;
  } else if (target !== currentExternalProvider) {
    resetExternalInputs();
    currentExternalProvider = target;
  }
  select.value = target;
  if (provider) {
    field.classList.add("is-hidden");
    externalDialog.querySelector(".dialog-title").textContent = t(EXTERNAL_PROVIDERS[provider].title);
  } else {
    field.classList.remove("is-hidden");
    externalDialog.querySelector(".dialog-title").textContent = t("external.title");
  }
  document.getElementById("external-status").textContent = "";
  externalDialog.showModal();
  updateExternalProvider();
  updateExternal();
  // Land on the control actually used first, not on the header Close button.
  const opened = provider || select.value;
  const first = opened === "rise"
    ? document.getElementById("external-rise-book")
    : (EXTERNAL_PROVIDERS[opened]?.file
      ? document.getElementById("external-file")
      : document.getElementById("external-address"));
  if (first) first.focus();
  riseState.openingFocus = opened === "rise" && first?.disabled ? document.activeElement : null;
}
document.querySelectorAll("[data-external-provider]").forEach(button => {
  button.addEventListener("click", () => openExternal(button.dataset.externalProvider));
});
document.getElementById("external-find-link").addEventListener("click", event => {
  event.preventDefault();
  const link = event.currentTarget.getAttribute("href");
  if (link) openSourceLink(link);
});
const externalRevisionLink = document.getElementById("external-revision-link");
if (externalRevisionLink) {
  externalRevisionLink.addEventListener("click", event => {
    event.preventDefault();
    const link = event.currentTarget.getAttribute("href");
    if (link) openSourceLink(link);
  });
}
document.getElementById("ctp-find-link").addEventListener("click", event => {
  event.preventDefault();
  const link = event.currentTarget.getAttribute("href");
  if (link) openSourceLink(link);
});
document.querySelectorAll("dialog").forEach(dialog => {
  function isHiddenInClosedDetails(el) {
    let node = el;
    while (node && node !== dialog) {
      const parent = node.parentElement;
      if (parent && parent.tagName === "DETAILS" && !parent.open) {
        const firstSummary = parent.children
          ? [...parent.children].find(child => child.tagName === "SUMMARY")
          : null;
        const isOwnSummary = firstSummary ? node === firstSummary : node.tagName === "SUMMARY";
        if (!isOwnSummary) return true;
      }
      node = parent;
    }
    return false;
  }
dialog.addEventListener("keydown", event => {
  if (event.key !== "Tab") return;
  if (typeof dialog.matches === "function" && !dialog.matches(":modal")) return;
  const focusable = [...dialog.querySelectorAll('button:not(:disabled), select:not(:disabled), input:not(:disabled), summary, textarea, a[href], [tabindex="0"]')]
    .filter(el => el.getClientRects().length && !el.disabled && el.tabIndex >= 0 && !isHiddenInClosedDetails(el));
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey) {
    if (document.activeElement === first || !dialog.contains(document.activeElement)) {
      event.preventDefault();
      last.focus();
      last.scrollIntoView({ block: "nearest" });
    }
  } else {
    if (document.activeElement === last || !dialog.contains(document.activeElement)) {
      event.preventDefault();
      first.focus();
      first.scrollIntoView({ block: "nearest" });
    }
  }
});
dialog.addEventListener("focusin", event => {
  if (event.target && typeof event.target.scrollIntoView === "function") {
    event.target.scrollIntoView({ block: "nearest" });
  }
});
});
externalDialog.addEventListener("cancel", event => { if (external.busy) event.preventDefault(); });
externalDialog.querySelector("form").addEventListener("submit", event => { if (external.busy) event.preventDefault(); });
externalDialog.addEventListener("close", () => {
  riseState.booksReqId++;
  riseState.sectionsReqId++;
  riseState.loadingBooks = false;
  riseState.loadingSections = false;
  if (riseState.selectedBook && !riseState.sections.length) {
    riseState.selectedBook = "";
  }
  hideRiseError();
  clearExternalPreview();
});
document.getElementById("external-cancel").addEventListener("click", async () => {
  if (!external.job) return;
  external.cancelling = true; updateExternal();
  document.getElementById("external-status").textContent = t("external.cancelling");
  try { await api().cancel_external(external.job); }
  catch { external.cancelling = false; externalError({ error: "external_network" }); updateExternal(); }
});
document.getElementById("external-fetch").addEventListener("click", async () => {
  const status = document.getElementById("external-status");
  const provider = document.getElementById("external-provider").value;
  clearExternalPreview(); external.busy = true; external.cancelling = false;
  status.classList.remove("is-error");
  status.textContent = t(EXTERNAL_PROVIDERS[provider]?.file ? "external.phase.reading" : "external.working");
  updateExternal();
  try {
    const started = await api().start_external_preview(provider, document.getElementById("external-address").value, document.getElementById("external-revision").value);
    if (started.error) { externalError(started); return; }
    external.job = started.job; updateExternal();
    const answer = await waitExternal(started.job);
    if (answer.error) {
      if (answer.error === "external_cancelled") status.textContent = t("external.cancelled");
      else externalError(answer);
      return;
    }
    external.token = answer.token; external.units = answer.units; external.report = Boolean(answer.details && answer.details.policy);
    showExternalExclusions(answer.details);
    if (provider === "rise" && answer.details && answer.details.coverage) {
      const cov = answer.details.coverage;
      riseState.totalUnits = cov.total_units ?? answer.units.length;
      riseState.totalRanges = Math.max(1, Math.ceil(riseState.totalUnits / (cov.per_page || 50)));
      syncRiseAddress();
      const covEl = document.getElementById("external-coverage");
      if (covEl) {
        const coverage = {
          returned: cov.returned_units ?? answer.units.length,
          total_units: cov.total_units ?? answer.units.length,
          accepted: cov.accepted_slices ?? answer.units.length,
          excluded: answer.details.excluded ? answer.details.excluded.length : 0,
        };
        covEl.textContent = t("external.rise.coverage",
          numberVars(coverage, "returned", "total_units", "accepted", "excluded"), coverage.total_units);
      }
    }
    document.getElementById("external-book").textContent = answer.title;
    document.getElementById("external-edition").value = answer.edition;
    document.getElementById("external-unit").replaceChildren(...answer.units.map((unit, idx) => {
      const option = document.createElement("option"); option.value = unit.id;
      const chars = typeof unit.characters === "number" ? unit.characters : (unit.characters?.length || 0);
      option.textContent = provider === "rise"
        ? t("external.rise.unit_label", { n: numberText(idx + 1), chars: numberText(chars) }, chars)
        : t("external.unit.label", numberVars(unit, "characters"), unit.characters);
      return option;
    }));
    const pages = answer.units.filter(unit => Number.isInteger(unit.page)).map(unit => unit.page);
    document.getElementById("external-range").classList.toggle("is-hidden", !pages.length);
    if (pages.length) { document.getElementById("external-from").value = pages[0]; document.getElementById("external-to").value = pages[pages.length - 1]; }
    document.getElementById("external-preview").classList.remove("is-hidden");
    const shown = await showExternalUnit();
    if (shown) {
      status.classList.remove("is-error");
      status.textContent = t(answer.units.length ? "external.ready" : "external.empty");
    }
  } catch {
    if (external.job) api().cancel_external(external.job)?.catch?.(() => {});
    externalError({ error: "external_network" });
  } finally {
    external.busy = false; external.job = ""; external.cancelling = false; updateExternal();
    if (externalDialog.open && !externalDialog.contains(document.activeElement)) {
      // A finished preview adds its body above: start reading there instead of
      // leaving focus stranded on the footer actions.
      const started = external.token && !document.getElementById("external-preview").classList.contains("is-hidden");
      (started ? document.getElementById("external-book") : document.getElementById("external-fetch")).focus();
    }
  }
});
function onExternalProvider() {
  const newProvider = document.getElementById("external-provider").value;
  if (!currentExternalProvider) {
    currentExternalProvider = newProvider;
  } else if (newProvider !== currentExternalProvider) {
    resetExternalInputs();
    currentExternalProvider = newProvider;
  }
  updateExternalProvider();
  updateExternal();
}
["input", "change"].forEach(evt => document.getElementById("external-provider").addEventListener(evt, onExternalProvider));
["external-address", "external-revision"].forEach(id => document.getElementById(id).addEventListener("input", () => {
  clearExternalPreview();
  updateExternal();
}));
document.getElementById("external-rise-book").addEventListener("change", event => {
  riseState.selectedBook = event.target.value;
  loadRiseSections(riseState.selectedBook);
});
document.getElementById("external-rise-book-prev").addEventListener("click", () => {
  if (riseState.booksPage > 1 && !riseState.loadingBooks) {
    loadRiseBooks(riseState.booksPage - 1);
  }
});
document.getElementById("external-rise-book-next").addEventListener("click", () => {
  if (riseState.booksPage < riseState.booksTotalPages && !riseState.loadingBooks) {
    loadRiseBooks(riseState.booksPage + 1);
  }
});
document.getElementById("external-rise-section").addEventListener("change", event => {
  riseState.selectedSection = event.target.value;
  riseState.range = 1;
  riseState.totalUnits = null;
  riseState.totalRanges = 1;
  clearExternalPreview();
  syncRiseAddress();
});
document.getElementById("external-rise-range-prev").addEventListener("click", () => {
  if (riseState.range > 1) {
    riseState.range--;
    clearExternalPreview();
    syncRiseAddress();
  }
});
document.getElementById("external-rise-range-next").addEventListener("click", () => {
  if (riseState.totalUnits !== null && riseState.range < riseState.totalRanges) {
    riseState.range++;
    clearExternalPreview();
    syncRiseAddress();
  }
});
document.getElementById("external-rise-retry").addEventListener("click", () => {
  if (typeof riseRetryAction === "function") riseRetryAction();
});
document.getElementById("external-report").addEventListener("click", async () => {
  if (!await ensureTargetFolder("external-status")) return;
  external.busy = true; updateExternal();
  try {
    const answer = await api().save_external_report(external.token);
    if (answer.error) { externalError(answer); return; }
    const status = document.getElementById("external-status");
    status.classList.remove("is-error"); status.textContent = t("external.report.saved", answer);
  } catch { externalError({ error: "network" }); }
  finally { external.busy = false; updateExternal(); }
});
document.getElementById("external-file").addEventListener("click", async () => {
  try {
    const answer = await api().pick_external_xml(t("external.filetype"));
    if (answer.path) { clearExternalPreview(); document.getElementById("external-address").value = answer.path; updateExternal(); }
  } catch { externalError({ error: "external_offline_unreadable" }); }
});
document.getElementById("external-unit").addEventListener("change", () => { updateExternal(); showExternalUnit().catch(() => externalError({ error: "external_network" })); });
document.getElementById("external-include").addEventListener("change", event => {
  const id = document.getElementById("external-unit").value;
  if (event.target.checked) external.selected.add(id); else external.selected.delete(id);
  document.getElementById("external-reviewed").checked = false; updateExternal();
});
document.getElementById("external-all").addEventListener("click", () => {
  if (external.selected.size === external.units.length) external.selected.clear();
  else external.units.forEach(unit => external.selected.add(unit.id));
  document.getElementById("external-reviewed").checked = false; updateExternal();
});
document.getElementById("external-range-select").addEventListener("click", () => {
  const from = Number(document.getElementById("external-from").value), to = Number(document.getElementById("external-to").value);
  const units = external.units.filter(unit => unit.page >= from && unit.page <= to);
  if (!Number.isSafeInteger(from) || !Number.isSafeInteger(to) || from < 1 || to < from || !units.length) { externalError({ error: "external_range" }); return; }
  external.selected = new Set(units.map(unit => unit.id));
  document.getElementById("external-reviewed").checked = false;
  document.getElementById("external-status").classList.remove("is-error");
  document.getElementById("external-status").textContent = t("external.ready");
  updateExternal();
});
["external-reviewed", "external-edition"].forEach(id => document.getElementById(id).addEventListener("input", updateExternal));
document.getElementById("external-source").addEventListener("click", event => { event.preventDefault(); const link = event.currentTarget.getAttribute("href"); if (link) openSourceLink(link); });
document.getElementById("external-import").addEventListener("click", async () => {
  if (!await ensureTargetFolder("external-status")) return;
  external.busy = true; updateExternal();
  const status = document.getElementById("external-status");
  status.classList.remove("is-error"); status.textContent = t("external.saving");
  try {
    const answer = await api().import_external(external.token, [...external.selected], document.getElementById("external-edition").value, document.getElementById("external-reviewed").checked);
    if (answer.error) { externalError(answer); return; }
    external.token = ""; external.saved = true; status.textContent = t("external.done", numberVars(answer.imported, "units", "skipped"), answer.imported.units);
    if (answer.library && !answer.library.error) { await acceptLibrary(answer.library); clearResults(); }
    else if (answer.library) { await refreshFailedImport(answer.library.error); externalError(answer.library); }
  } catch { externalError({ error: "external_network" }); }
  finally { external.busy = false; updateExternal(); }
});
const externalHistory = { books: [] };
function showExternalHistory() {
  const details = document.getElementById("external-history-details"), parts = document.getElementById("external-history-parts");
  details.replaceChildren(); parts.replaceChildren();
  const book = externalHistory.books[document.getElementById("external-history-book").selectedIndex];
  if (!book) return;
  const status = document.getElementById("external-history-status");
  if (book.error) { status.textContent = errorText(book.error); return; }
  status.textContent = "";
  for (const [key, value] of [["external.edition", book.edition], ["external.history.folder", book.folder], ["external.history.count", book.units]]) {
    const term = document.createElement("dt"), definition = document.createElement("dd");
    term.textContent = t(key); definition.textContent = String(value); details.append(term, definition);
  }
  book.receipts.forEach((receipt, index) => {
    const item = document.createElement("li"), heading = document.createElement("p"), selected = document.createElement("p");
    heading.textContent = t("external.history.part", { n: numberText(index + 1), units: numberText(receipt.selected.length) }, receipt.selected.length);
    selected.textContent = receipt.selected.join(", "); item.append(heading, selected);
    if (receipt.details) {
      const exclusions = document.createElement("p");
      exclusions.textContent = externalExclusionSummary(receipt.details);
      item.append(exclusions);
    }
    receipt.downloads.forEach(download => {
      const hash = document.createElement("code"), line = document.createElement("p");
      const rawUrl = typeof download.url === "string" ? download.url : "";
      let sourceNode;
      if (/^https?:\/\//.test(rawUrl)) {
        sourceNode = document.createElement("a");
        sourceNode.textContent = rawUrl;
        sourceNode.href = rawUrl;
        sourceNode.addEventListener("click", event => { event.preventDefault(); openSourceLink(rawUrl); });
      } else {
        sourceNode = document.createElement("span");
        sourceNode.textContent = rawUrl;
      }
      hash.textContent = t("external.history.checksum", { sha256: download.sha256 });
      line.append(sourceNode, document.createElement("br"), hash); item.append(line);
    });
    parts.append(item);
  });
}
document.getElementById("external-history-book").addEventListener("change", showExternalHistory);
let historyCheck = 0;
async function refreshHistoryAvailability() {
  const button = document.getElementById("external-history-open");
  const note = document.getElementById("external-history-note");
  if (!button || !note) return;
  const check = ++historyCheck;
  try {
    const bridge = api();
    const answer = typeof bridge.has_external_history === "function"
      ? await bridge.has_external_history()
      : await bridge.external_history();
    if (check !== historyCheck) return;
    if (answer.error) {
      // A failed check is not proof that history is absent; leave the entry
      // available so the dialog can report the error.
      button.disabled = false;
      note.classList.add("is-hidden");
      return;
    }
    const available = typeof answer.available === "boolean"
      ? answer.available
      : (Array.isArray(answer.books) && answer.books.length > 0);
    button.disabled = !available;
    note.classList.toggle("is-hidden", available);
  } catch {
    if (check !== historyCheck) return;
    button.disabled = false;
    note.classList.add("is-hidden");
  }
}
document.getElementById("external-history-open").addEventListener("click", async () => {
  const status = document.getElementById("external-history-status");
  document.getElementById("external-history-dialog").showModal();
  document.getElementById("external-history-details").replaceChildren(); document.getElementById("external-history-parts").replaceChildren();
  document.getElementById("external-history-book").replaceChildren(); status.textContent = t("external.history.loading");
  try {
    const answer = await api().external_history();
    if (answer.error) { status.textContent = errorText(answer.error); return; }
    externalHistory.books = answer.books;
    document.getElementById("external-history-book").replaceChildren(...answer.books.map(book => new Option(book.title || book.book, book.book)));
    if (answer.books.length) showExternalHistory(); else status.textContent = t("external.history.empty");
  } catch { status.textContent = t("error.network"); }
});

// Institute original-text releases (cpe.local.portal, cpe.local.releases): the dialog
// asks for the institute, the release and the folder, in that order. The download and
// conversion run on the bridge's own thread, so the window stays usable while the
// bottom left line shows the work is running.
const INSTITUTES = ["nikh", "itkc", "aks"];
const releaseDialog = document.getElementById("release-dialog");
const release = { datasets: [], institute: "", pk: "" };

function choice(name, value, title, detail, extra) {
  const label = document.createElement("label");
  label.className = "choice";
  const input = document.createElement("input");
  input.type = "radio";
  input.name = name;
  input.value = value;
  const text = document.createElement("span");
  text.className = "choice-text";
  const strong = document.createElement("strong");
  strong.textContent = title;
  const small = document.createElement("span");
  small.className = "choice-detail";
  small.textContent = detail;
  text.append(strong, small);
  if (extra) text.append(extra);
  label.append(input, text);
  return label;
}
function renderInstitutes() {
  const box = document.getElementById("release-institutes");
  box.replaceChildren(...INSTITUTES.map(code => {
    const label = choice("release-institute", code, t(`release.inst.${code}`), t(`release.inst.${code}.desc`));
    const input = label.querySelector("input");
    input.checked = release.institute === code;
    input.addEventListener("change", () => { release.institute = code; release.pk = ""; renderDatasets(); updateRelease(); });
    return label;
  }));
}
function renderDatasets() {
  const box = document.getElementById("release-datasets");
  document.getElementById("release-dataset-hint").classList.toggle("is-hidden", Boolean(release.institute));
  box.replaceChildren(...release.datasets.filter(d => d.institute === release.institute).map(d => {
    const rights = document.createElement("span");
    rights.className = "choice-detail";
    rights.textContent = t(`release.rights.${d.rights}`);
    const page = document.createElement("button");
    page.type = "button";
    page.className = "link-button";
    page.textContent = t("release.page");
    page.addEventListener("click", () => openSourceLink(d.page));
    const label = choice("release-dataset", d.pk, t(`release.ds.${d.pk}`), t(`release.ds.${d.pk}.desc`), rights);
    const input = label.querySelector("input");
    input.checked = release.pk === d.pk;
    input.addEventListener("change", () => { release.pk = d.pk; updateRelease(); });
    // A button inside the label would become part of the choice's name. Several
    // datasets offer the same link, so it names the one it opens.
    page.setAttribute("aria-label", t("review.item_action", { item: t(`release.ds.${d.pk}`), action: page.textContent }));
    const card = document.createElement("div");
    card.className = "choice has-link";
    label.className = "choice-main";
    card.append(label, page);
    return card;
  }));
}
function updateRelease() {
  document.getElementById("release-start").disabled = !release.pk;
}
document.getElementById("release-open").addEventListener("click", async () => {
  const status = document.getElementById("release-status");
  if (status) { status.textContent = ""; status.classList.remove("is-error"); }
  try {
    if (!release.datasets.length) release.datasets = await api().datasets();
    renderInstitutes();
    renderDatasets();
    updateRelease();
    releaseDialog.showModal();
    const firstInstitute = document.querySelector("#release-institutes input");
    if (firstInstitute) firstInstitute.focus();
  } catch {
    renderInstitutes();
    renderDatasets();
    updateRelease();
    releaseDialog.showModal();
    if (status) {
      status.classList.add("is-error");
      status.textContent = t("error.portal_failed");
    }
  }
});
function formatBytes(bytes) {
  const locale = (typeof document !== "undefined" && document.documentElement?.lang) || "en";
  const n = Number(bytes) || 0;
  if (n >= 1024 * 1024) {
    const scaled = (n / (1024 * 1024)).toLocaleString(locale, {
      minimumFractionDigits: 1,
      maximumFractionDigits: 1,
    });
    return `${scaled} MiB`;
  }
  if (n >= 1024) return `${numberText(Math.round(n / 1024))} KiB`;
  return `${numberText(n)} B`;
}
function releaseProgressText(state) {
  if (state.cancelling) return t("release.cancelling");
  if (state.phase === "downloading") {
    if (state.size_known && state.total > 0) {
      const base = t("release.phase.downloading_sized", {
        received: formatBytes(state.received),
        total: formatBytes(state.total),
      });
      return state.total >= 50 * 1024 * 1024 ? joinText([base, t("release.large_notice")]) : base;
    }
    return t("release.phase.downloading_unknown", { received: formatBytes(state.received) });
  }
  if (state.phase === "importing") {
    return state.total_files > 0
      ? t("release.phase.importing_count", { done: numberText(state.done_files), total: numberText(state.total_files) }, state.total_files)
      : t("release.phase.importing");
  }
  return t("release.phase.reading");
}
async function waitRelease(jobId) {
  const progress = document.getElementById("release-progress");
  const detail = document.getElementById("release-progress-detail");
  const cancelBtn = document.getElementById("release-cancel");
  let shownKey = "", shownAt = 0;
  if (progress) {
    progress.removeAttribute("value");
    progress.classList.remove("is-hidden");
  }
  if (detail) {
    detail.textContent = t("release.phase.reading");
    detail.classList.remove("is-hidden");
  }
  if (cancelBtn) {
    cancelBtn.disabled = false;
    cancelBtn.classList.remove("is-hidden");
    cancelBtn.onclick = async () => {
      cancelBtn.disabled = true;
      try { await api().cancel_release_import(jobId); } catch {}
    };
  }
  try {
    while (true) {
      const state = await api().release_progress(jobId);
      if (state.error) return state;
      if (state.done) return state.answer || { error: "import_internal" };
      if (progress) {
        if (state.phase === "downloading" && state.size_known && state.total > 0) {
          progress.max = state.total;
          progress.value = state.received;
        } else if (state.phase === "importing" && state.total_files > 0) {
          progress.max = state.total_files;
          progress.value = state.done_files;
        } else {
          progress.removeAttribute("value");
        }
      }
      const key = state.cancelling ? "cancelling" : state.phase;
      const now = Date.now();
      if (detail && (key !== shownKey || now - shownAt >= STATUS_REFRESH_MS)) {
        detail.textContent = releaseProgressText(state);
        shownKey = key;
        shownAt = now;
      }
      await new Promise(resolve => setTimeout(resolve, 250));
    }
  } catch (error) {
    try {
      if (typeof api().cancel_release_import === "function") {
        await api().cancel_release_import(jobId);
      }
    } catch {}
    throw error;
  } finally {
    if (progress) {
      progress.removeAttribute("value");
      progress.classList.add("is-hidden");
    }
    if (detail) {
      detail.textContent = "";
      detail.classList.add("is-hidden");
    }
    if (cancelBtn) {
      cancelBtn.disabled = false;
      cancelBtn.classList.add("is-hidden");
      cancelBtn.onclick = null;
    }
  }
}
async function startAndWaitRelease(startCall) {
  const started = await startCall();
  if (started && typeof started.job === "string" && started.job) {
    return await waitRelease(started.job);
  }
  return started;
}
async function runRelease(taskText, call, name) {
  const from = currentView;
  const task = beginLocalBusy();
  releaseDialog.setAttribute("aria-busy", "true");
  batchDialog.setAttribute("aria-busy", "true");
  try { await runReleaseTask(taskText, call, name, from); }
  finally {
    releaseDialog.setAttribute("aria-busy", "false");
    batchDialog.setAttribute("aria-busy", "false");
    endLocalBusy(task);
  }
}
async function runReleaseTask(taskText, call, name, from) {
  const status = document.getElementById("status");
  const task = document.getElementById("task");
  const taskTextEl = document.getElementById("task-text");
  const opener = document.getElementById("release-open");
  const writeLive = (el, text, opts) => {
    if (typeof setLiveStatusText === "function") setLiveStatusText(el, text, opts);
    else if (el) el.textContent = text || "";
  };
  status.classList.remove("is-error");
  writeLive(status, "");
  document.getElementById("batch-details").classList.add("is-hidden");
  opener.disabled = true;
  task.title = t("release.working");
  task.classList.remove("is-inactive");
  writeLive(taskTextEl, taskText, { reannounce: true });
  let answer;
  try {
    answer = await call();
  } catch {
    answer = { error: "import_internal" };
  } finally {
    task.classList.add("is-inactive");
    writeLive(taskTextEl, "");
  }
  if (answer.cancelled) return;
  // The outcome is reported in the search view. A cancelled picker leaves the
  // reader where they were, and so does an import they have navigated away from.
  if (currentView === from) showView("search");
  if (answer.error) {
    const bar = document.getElementById("results-bar");
    const wasHidden = Boolean(bar?.classList?.contains("is-hidden"))
      || Boolean(document.body?.classList?.contains("reading-only"));
    status.classList.add("is-error");
    writeLive(status, errorText(answer.error, answer), { reannounce: true, defer: wasHidden });
    syncResultsBar();
    return;
  }
  // Saved texts need a fresh folder snapshot before they can be searched.
  const unopened = answer.library && answer.library.error ? answer.library : null;
  if (unopened) await refreshFailedImport(unopened.error);
  if (answer.library && !unopened) {
    await acceptLibrary(answer.library);
    clearResults();
  }
  if (answer.batch) {
    showBatch(answer.batch, answer.source, unopened);
    return;
  }
  if (unopened) {
    status.classList.add("is-error");
    status.textContent = joinSentences([t("release.unopened", unopened), errorText(unopened.error, unopened)]);
    syncResultsBar();
    return;
  }
  // A Word import says how many paragraphs with Han characters it left out as
  // translation or notes (cpe.local.docx_import); each book's report lists them.
  if (answer.word) {
    const word = numberVars(answer.word, "files", "kept", "left_out", "glyphs", "references");
    const lines = [t(answer.word.left_out ? "word.done.left_out" : "word.done", word, answer.word.files)];
    if (answer.word.glyphs) lines.push(t("word.glyphs", word, answer.word.glyphs));
    if (answer.word.references) lines.push(t("word.references", word, answer.word.references));
    status.textContent = joinSentences(lines);
    syncResultsBar();
    return;
  }
  // An institute release may leave out articles it cannot write faithfully
  // (cpe.nikh.importer); the count and the report's place are said with the result.
  const key = answer.imported.skipped_articles ? "release.done.skipped" : "release.done";
  status.textContent = t(key, numberVars({ ...answer.imported, book: name || answer.imported.book },
    "articles", "skipped_articles"), answer.imported.articles);
  syncResultsBar();
}
const batchDialog = document.getElementById("batch-dialog");
// One entry per release file of a folder import. Paths and titles come from the
// researcher's files, so they are set as text only.
function batchItem(item) {
  const li = document.createElement("li");
  li.classList.toggle("is-failed", item.status === "failed");
  const head = document.createElement("p");
  head.className = "batch-line";
  const file = document.createElement("span");
  file.className = "batch-file";
  file.textContent = item.path;
  const state = document.createElement("span");
  state.className = "batch-state";
  state.textContent = t(`batch.status.${item.status}`);
  head.append(file, state);
  li.append(head);
  const lines = [];
  if (item.status === "failed") lines.push(errorText(item.code, item));
  else lines.push(t("batch.item.saved", numberVars(item, "articles"), item.articles));
  if (item.skipped_articles) lines.push(t("batch.item.excluded", numberVars(item, "skipped_articles"), item.skipped_articles));
  for (const text of lines) {
    const line = document.createElement("p");
    line.className = "batch-line";
    line.textContent = text;
    li.append(line);
  }
  return li;
}
// A folder import is shown as clean only when every file was imported or was
// already there and no article was left out; otherwise the status line says what
// failed or was left out, and the details list every file.
function showBatch(batch, source, unopened) {
  const status = document.getElementById("status");
  const details = document.getElementById("batch-details");
  const summary = batch.total
    ? t(batch.failed || batch.excluded_articles ? "batch.summary.issues" : "batch.summary",
      numberVars(batch, "total", "imported", "skipped", "failed", "excluded_articles"), batch.total)
    : t("batch.none", { source });
  document.getElementById("batch-summary").textContent = summary;
  const load = document.getElementById("batch-load");
  load.textContent = unopened ? t("release.unopened", unopened) : "";
  load.classList.toggle("is-hidden", !unopened);
  document.getElementById("batch-items").replaceChildren(...batch.items.map(batchItem));
  status.classList.toggle("is-error", Boolean(unopened || batch.failed));
  status.textContent = unopened ? t("release.unopened", unopened) : summary;
  details.classList.toggle("is-hidden", !batch.total);
  syncResultsBar();
}
document.getElementById("batch-details").addEventListener("click", () => batchDialog.showModal());
document.getElementById("release-start").addEventListener("click", async () => {
  const { pk } = release;
  if (!pk) return;
  if (!await ensureTargetFolder("release-status")) return;
  const name = t(`release.ds.${pk}`);
  releaseDialog.close();
  const call = typeof api().start_release_download === "function"
    ? () => startAndWaitRelease(() => api().start_release_download(pk, library.folder))
    : () => api().import_dataset(pk, library.folder);
  runRelease(t("release.background.download", { name }), call, name);
});
async function pickLocalRelease({ chooseMethod, chooseArgs = [], startMethod, resultKey, fallback }) {
  if (!await ensureTargetFolder("release-status")) return;
  const status = document.getElementById("release-status");
  if (status) { status.textContent = ""; status.classList.remove("is-error"); }
  const bridge = api();
  if (typeof bridge[chooseMethod] === "function" && typeof bridge[startMethod] === "function") {
    let chosen;
    try {
      chosen = await bridge[chooseMethod](...chooseArgs);
    } catch {
      chosen = { error: "network" };
    }
    if (chosen?.error) {
      if (status) {
        status.classList.add("is-error");
        status.textContent = errorText(chosen.error, chosen);
      }
      return;
    }
    if (!chosen || chosen.cancelled || !chosen[resultKey]) return;
    releaseDialog.close();
    runRelease(t("release.background"), () => startAndWaitRelease(() => api()[startMethod](chosen[resultKey], library.folder)), "");
    return;
  }
  releaseDialog.close();
  runRelease(t("release.background"), fallback, "");
}
document.getElementById("release-directory").addEventListener("click", () => pickLocalRelease({
  chooseMethod: "choose_release_directory",
  startMethod: "start_release_directory",
  resultKey: "source",
  fallback: () => api().import_releases(library.folder),
}));
document.getElementById("release-file").addEventListener("click", () => pickLocalRelease({
  chooseMethod: "choose_release_file",
  chooseArgs: [t("release.filetype")],
  startMethod: "start_release_file",
  resultKey: "path",
  fallback: () => api().import_release(t("release.filetype"), library.folder),
}));

const form = document.getElementById("search");
function mode() { return form.querySelector("input[name=mode]:checked").value; }
// Generated by scripts.sync_sources. Edit cpe/sources.py.
const SOURCES = ["local", "itkc", "ndl", "cbeta", "cyberseodang", "docusky", "historydb", "sillok", "ith", "nahf", "nrich", "vietdien", "sat", "aksarchive", "ships", "engishiki", "thdl", "csid", "cand", "kyudb", "woodslip", "mokkanko", "ryuoki", "fosizhi", "uigwe", "nrich_epigraphy", "jicheng", "diary", "regional", "jozen", "jurin", "shinshu", "sinoryukyu", "huidian", "sinicacorp", "waks"];
const ONLINE = SOURCES.filter(code => code !== "local");
const SOURCE_REGIONS = Object.freeze([
  { id: "korea", label: "sources.region.korea", sources: ["itkc", "cyberseodang", "historydb", "sillok", "nahf", "nrich", "aksarchive", "kyudb", "uigwe", "nrich_epigraphy", "diary", "regional", "waks"] },
  { id: "japan", label: "sources.region.japan", sources: ["ndl", "sat", "ships", "engishiki", "cand", "mokkanko", "ryuoki", "jozen", "jurin", "shinshu"] },
  { id: "china", label: "sources.region.china", sources: ["csid"] },
  { id: "taiwan", label: "sources.region.taiwan", sources: ["cbeta", "docusky", "ith", "thdl", "woodslip", "fosizhi", "jicheng", "sinoryukyu", "huidian", "sinicacorp"] },
  { id: "vietnam", label: "sources.region.vietnam", sources: ["vietdien"] },
]);
const EXTERNAL_ONLY_SOURCES = ["historydb", "aksarchive", "ships", "engishiki", "jicheng"];
// End generated sources.

// Several sources can be searched at once, each in its own panel (at most four: 田).
const MAX_SOURCES = 4;
const sourceChips = document.getElementById("source-chips");
const sourceOptions = new Map();
const sourceHelpButtons = new Map();
const sourceRegionGrids = new Map();
const sourceRegions = [];
for (const region of SOURCE_REGIONS) {
  const section = document.createElement("details");
  section.className = "source-region";
  section.dataset.sourceRegion = region.id;
  const heading = document.createElement("h4");
  heading.id = `source-region-${region.id}`;
  const name = document.createElement("span");
  name.dataset.i18n = region.label;
  const count = document.createElement("span");
  count.className = "source-region-count";
  count.textContent = numberText(region.sources.length);
  const selected = document.createElement("span");
  selected.className = "source-region-selected is-hidden";
  heading.append(name, count, selected);
  const summary = document.createElement("summary");
  summary.append(heading);
  section.setAttribute("aria-labelledby", heading.id);
  const grid = document.createElement("div");
  grid.className = "source-region-grid";
  section.append(summary, grid);
  sourceChips.appendChild(section);
  sourceRegions.push({ section, selected, sources: region.sources, chosen: [] });
  for (const code of region.sources) sourceRegionGrids.set(code, grid);
}
// The disc and the mark are separate shapes so style.css (.source-help) can
// fill the disc and invert the mark on hover; index.html #mode-help repeats
// this markup and must keep the same two classes.
function sourceInfoIcon() {
  const svg = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(svg, "svg");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("aria-hidden", "true");
  icon.setAttribute("focusable", "false");
  const disc = document.createElementNS(svg, "circle");
  disc.setAttribute("class", "info-disc");
  disc.setAttribute("cx", "12");
  disc.setAttribute("cy", "12");
  disc.setAttribute("r", "9");
  const mark = document.createElementNS(svg, "path");
  mark.setAttribute("class", "info-mark");
  mark.setAttribute("d", "M12 9v.01M12 12v5");
  icon.append(disc, mark);
  return icon;
}
const sourceBoxes = ONLINE.map(code => {
  const option = document.createElement("div");
  option.className = "source-option";
  option.dataset.source = code;
  const label = document.createElement("label");
  label.className = "chip";
  const box = document.createElement("input");
  box.type = "checkbox";
  box.value = code;
  box.checked = false;
  const name = document.createElement("span");
  name.dataset.i18n = `source.${code}`;
  label.append(box, " ", name);
  const help = document.createElement("button");
  help.type = "button";
  help.className = "source-help";
  help.dataset.i18nTitle = "source.help";
  help.append(sourceInfoIcon());
  help.setAttribute("aria-controls", "source-guide");
  help.setAttribute("aria-expanded", "false");
  help.addEventListener("click", () => showSourceGuide(code));
  option.append(label, help);
  sourceOptions.set(code, option);
  sourceHelpButtons.set(code, help);
  sourceRegionGrids.get(code).appendChild(option);
  return box;
});
const localFilesHelp = document.getElementById("local-files-help");
localFilesHelp.append(sourceInfoIcon());
localFilesHelp.addEventListener("click", () => showSourceGuide("local"));
sourceHelpButtons.set("local", localFilesHelp);
sourceOptions.set("local", document.getElementById("local-files-help-row"));

// SHIPS exposes separate public databases under one provider. The diary database
// and Dai Nihon Shiryō already use different native query fields, so the source
// prepares one official search URL for the chosen database; it fetches no rows.
const shipsBox = sourceBoxes[ONLINE.indexOf("ships")];
const shipsDatabases = ["diaries", "dai_nihon", "komonjo", "nara", "heian", "kamakura", "nanbokucho"];
const shipsControls = document.createElement("span");
shipsControls.className = "ships-controls is-hidden";
const shipsDatabaseSelect = document.createElement("select");
shipsDatabaseSelect.className = "ships-database";
shipsDatabaseSelect.dataset.i18nAria = "source.ships.database_label";
for (const database of shipsDatabases) {
  const option = document.createElement("option");
  option.value = database;
  option.dataset.i18n = `source.ships.database.${database}`;
  shipsDatabaseSelect.appendChild(option);
}
shipsDatabaseSelect.value = "diaries";
shipsControls.append(shipsDatabaseSelect);
sourceOptions.get("ships").appendChild(shipsControls);
let shipsDatabase = "diaries";
shipsDatabaseSelect.addEventListener("change", async () => {
  shipsDatabase = shipsDatabaseSelect.value;
  shipsBox.checked = true;
  updateSource();
  await saveSources();
});
shipsBox.addEventListener("change", () => {
  shipsControls.classList.toggle("is-hidden", !shipsBox.checked);
});

// The exclusion is a native collection filter. It must reach the provider
// before paging or all twenty references can still come from Rekidai Hoan.
// Sources whose site offers no HTTPS. tests/test_gui.py checks them against the clients.
const HTTP_SOURCES = ["itkc", "csid", "sinoryukyu", "huidian"];
const httpControls = new Map();
for (const code of HTTP_SOURCES) {
  const box = sourceBoxes[ONLINE.indexOf(code)];
  const controls = document.createElement("div");
  controls.className = "archive-controls is-hidden";
  const warning = document.createElement("small");
  warning.id = code + "-transport-warning";
  warning.className = "transport-warning";
  warning.dataset.i18n = "source.http_warning";
  box.setAttribute("aria-describedby", warning.id);
  controls.appendChild(warning);
  sourceOptions.get(code).appendChild(controls);
  httpControls.set(code, { box, controls });
}
const sinoryukyuControls = httpControls.get("sinoryukyu").controls;
sinoryukyuControls.setAttribute("role", "group");
sinoryukyuControls.dataset.i18nAria = "source.sinoryukyu.collection_label";
const sinoryukyuFilter = document.createElement("label");
sinoryukyuFilter.className = "archive-filter";
const excludeRekidai = document.createElement("input");
excludeRekidai.type = "checkbox";
excludeRekidai.id = "exclude-rekidai";
const excludeLabel = document.createElement("span");
excludeLabel.dataset.i18n = "source.sinoryukyu.collection.exclude_rekidai";
sinoryukyuFilter.append(excludeRekidai, excludeLabel);
sinoryukyuControls.prepend(sinoryukyuFilter);
let sinoryukyuCollection = "all";
function setSinoryukyuCollection(value) {
  sinoryukyuCollection = value === "exclude_rekidai" ? value : "all";
  excludeRekidai.checked = sinoryukyuCollection === "exclude_rekidai";
}
excludeRekidai.addEventListener("change", async () => {
  setSinoryukyuCollection(excludeRekidai.checked ? "exclude_rekidai" : "all");
  updateSource();
  await saveSources();
});

function createCollectionSelector({
  source,
  defaultValue,
  fallbackItems = null,
  noteId = "",
  noteKey = "",
  noteValue = "",
  onChange,
}) {
  const box = sourceBoxes[ONLINE.indexOf(source)];
  const controls = document.createElement("span");
  controls.className = `${source}-controls is-hidden`;
  const label = document.createElement("label");
  label.dataset.i18n = `source.${source}.collection_label`;
  const select = document.createElement("select");
  select.id = label.htmlFor = `${source}-collection`;
  select.className = `${source}-collection`;
  const note = noteId ? document.createElement("small") : null;
  if (note) {
    note.id = noteId;
    note.dataset.i18n = noteKey;
    controls.append(label, select, note);
  } else {
    controls.append(label, select);
  }
  sourceOptions.get(source).appendChild(controls);
  const set = value => {
    const selected = Array.from(select.options).some(option => option.value === value)
      ? value : defaultValue;
    select.value = selected;
    if (note) {
      const showNote = selected === noteValue;
      note.classList.toggle("is-hidden", !showNote);
      if (showNote) select.setAttribute("aria-describedby", note.id);
      else select.removeAttribute("aria-describedby");
    }
    onChange(selected);
  };
  const fill = catalog => {
    const items = fallbackItems ? (catalog?.items || fallbackItems) : catalog.items;
    select.replaceChildren();
    for (const entry of items) {
      const option = document.createElement("option");
      option.value = entry.id;
      option.dataset.i18n = `source.${source}.collection.${entry.id}`;
      option.textContent = t(option.dataset.i18n);
      select.appendChild(option);
    }
    set(fallbackItems ? catalog?.default : catalog.default);
  };
  select.addEventListener("change", async () => {
    set(select.value);
    box.checked = true;
    updateSource();
    await saveSources();
  });
  return { box, controls, select, fill, set };
}

const kyudbBox = sourceBoxes[ONLINE.indexOf("kyudb")];
let kyudbCollection = "GMS";
const kyudbSelector = createCollectionSelector({
  source: "kyudb",
  defaultValue: "GMS",
  noteId: "kyudb-mixed",
  noteKey: "source.kyudb.mixed",
  noteValue: "MGO",
  onChange: value => { kyudbCollection = value; },
});
const kyudbControls = kyudbSelector.controls;
const kyudbSelect = kyudbSelector.select;
function fillKyudbCollections(catalog) { kyudbSelector.fill(catalog); }
function setKyudbCollection(value) { kyudbSelector.set(value); }

const ryuokiBox = sourceBoxes[ONLINE.indexOf("ryuoki")];
let ryuokiCollection = "01";
const ryuokiSelector = createCollectionSelector({
  source: "ryuoki",
  defaultValue: "01",
  fallbackItems: [{ id: "01" }, { id: "05" }],
  noteId: "ryuoki-layer-note",
  noteKey: "source.ryuoki.shioki_note",
  noteValue: "05",
  onChange: value => { ryuokiCollection = value; },
});
const ryuokiControls = ryuokiSelector.controls;
const ryuokiSelect = ryuokiSelector.select;
function fillRyuokiCollections(catalog) { ryuokiSelector.fill(catalog); }
function setRyuokiCollection(value) { ryuokiSelector.set(value); }

const sinicacorpBox = sourceBoxes[ONLINE.indexOf("sinicacorp")];
let sinicacorpCollection = "akiwi";
const sinicacorpSelector = createCollectionSelector({
  source: "sinicacorp",
  defaultValue: "akiwi",
  fallbackItems: [{ id: "akiwi" }, { id: "dkiwi" }],
  onChange: value => { sinicacorpCollection = value; },
});
const sinicacorpControls = sinicacorpSelector.controls;
const sinicacorpSelect = sinicacorpSelector.select;
function fillSinicacorpCollections(catalog) { sinicacorpSelector.fill(catalog); }
function setSinicacorpCollection(value) { sinicacorpSelector.set(value); }

// The integrated NIKH search is an official browser launcher (db.history.go.kr
// robots.txt disallows automated access). It carries only the chosen era portal.
const historydbBox = sourceBoxes[ONLINE.indexOf("historydb")];
const historydbSites = ["diachronic", "ancient", "goryeo", "joseon", "modern", "contemp"];
const historydbControls = document.createElement("span");
historydbControls.className = "historydb-controls is-hidden";
const historydbSiteSelect = document.createElement("select");
historydbSiteSelect.className = "historydb-site";
historydbSiteSelect.dataset.i18nAria = "source.historydb.site_label";
for (const site of historydbSites) {
  const option = document.createElement("option");
  option.value = site;
  option.dataset.i18n = `source.historydb.site.${site}`;
  historydbSiteSelect.appendChild(option);
}
historydbSiteSelect.value = "joseon";
historydbControls.append(historydbSiteSelect);
sourceOptions.get("historydb").appendChild(historydbControls);
let historydbSite = "joseon";

historydbSiteSelect.addEventListener("change", async () => {
  historydbSite = historydbSiteSelect.value;
  historydbBox.checked = true;
  updateSource();
  await saveSources();
});
historydbBox.addEventListener("change", () => {
  historydbControls.classList.toggle("is-hidden", !historydbBox.checked);
});

// NAHF returns rows only for one source-library collection at a time. The
// collection catalog is local metadata; the selected id is sent with the query.
const nahfBox = sourceBoxes[ONLINE.indexOf("nahf")];
const nahfControls = document.createElement("span");
nahfControls.className = "nahf-controls is-hidden";
const nahfItemSelect = document.createElement("select");
nahfItemSelect.className = "nahf-item";
nahfItemSelect.dataset.i18nAria = "source.nahf.item";
const nahfPrompt = document.createElement("option");
nahfPrompt.value = "";
nahfPrompt.dataset.i18n = "source.nahf.item_prompt";
nahfItemSelect.appendChild(nahfPrompt);
let nahfItem = "";
let nahfCatalogLoaded = false;
let nahfLoading = false;
// The sub-option choices are saved beside the source list. They are applied
// before the catalogues load, so the NAHF collection can be restored once its
// options arrive.
function applySourceOptions(options) {
  setKyudbCollection(options?.kyudb_collection);
  setSinoryukyuCollection(options?.sinoryukyu_collection);
  setRyuokiCollection(options?.ryuoki_collection);
  setSinicacorpCollection(options?.sinicacorp_collection);
  if (!options || typeof options !== "object") return;
  if (
    typeof options.historydb_site === "string"
    && historydbSites.includes(options.historydb_site)
  ) {
    historydbSite = options.historydb_site;
    historydbSiteSelect.value = historydbSite;
  }
  if (typeof options.nahf_item === "string") nahfItem = options.nahf_item;
  if (
    typeof options.ships_database === "string"
    && shipsDatabases.includes(options.ships_database)
  ) {
    shipsDatabase = options.ships_database;
    shipsDatabaseSelect.value = shipsDatabase;
  }
}
nahfControls.append(nahfItemSelect);
sourceOptions.get("nahf").appendChild(nahfControls);

function fillNahfItems(items) {
  const keep = nahfItem;
  nahfItemSelect.replaceChildren();
  const prompt = document.createElement("option");
  prompt.value = "";
  prompt.dataset.i18n = "source.nahf.item_prompt";
  prompt.textContent = t(prompt.dataset.i18n);
  nahfItemSelect.appendChild(prompt);
  for (const entry of items) {
    const option = document.createElement("option");
    option.value = entry.id;
    option.textContent = entry.label || entry.id;
    nahfItemSelect.appendChild(option);
  }
  nahfItem = items.some(entry => entry.id === keep) ? keep : "";
  nahfItemSelect.value = nahfItem;
}

async function loadNahfItems() {
  if (nahfCatalogLoaded || nahfLoading) return;
  nahfLoading = true;
  const loading = document.createElement("option");
  loading.value = "";
  loading.textContent = t("source.nahf.catalog_loading");
  nahfItemSelect.replaceChildren(loading);
  try {
    const answer = await api().nahf_catalog();
    if (answer.error || !Array.isArray(answer.items)) {
      const failed = document.createElement("option");
      failed.value = "";
      failed.disabled = true;
      failed.dataset.i18n = "source.nahf.catalog_failed"; failed.textContent = t("source.nahf.catalog_failed");
      nahfItemSelect.replaceChildren(failed);
      return;
    }
    nahfCatalogLoaded = true;
    fillNahfItems(answer.items);
  } catch {
    const failed = document.createElement("option");
    failed.value = "";
    failed.disabled = true;
    failed.dataset.i18n = "source.nahf.catalog_failed"; failed.textContent = t("source.nahf.catalog_failed");
    nahfItemSelect.replaceChildren(failed);
  } finally {
    nahfLoading = false;
  }
}

nahfItemSelect.addEventListener("change", async () => {
  nahfItem = nahfItemSelect.value;
  nahfBox.checked = true;
  updateSource();
  await saveSources();
});
nahfBox.addEventListener("change", () => {
  nahfControls.classList.toggle("is-hidden", !nahfBox.checked);
  if (nahfBox.checked) loadNahfItems();
});

// DocuSky searches one public database at a time. The dropdown offers the reviewed
// database plus every database the provider's public catalogue lists; those are
// labelled unreviewed, because their body layers have not been inspected.
const docuskyBox = sourceBoxes[ONLINE.indexOf("docusky")];
const docuskyProfiles = document.createElement("span");
docuskyProfiles.className = "docusky-profiles is-hidden";
const docuskyLabel = document.createElement("span");
docuskyLabel.dataset.i18n = "source.docusky.database";
const docuskySelect = document.createElement("select");
docuskySelect.className = "docusky-database";
docuskySelect.dataset.i18nAria = "source.docusky.database";
const reviewedOption = document.createElement("option");
reviewedOption.value = "docusky";
reviewedOption.dataset.i18n = "source.docusky";
docuskySelect.appendChild(reviewedOption);
const docuskyUnreviewed = new Map();
function docuskyOption(source, database, reviewed = false) {
  const option = document.createElement("option");
  option.value = source;
  option.textContent = reviewed ? database : docuskyUnreviewedName(database);
  docuskySelect.appendChild(option);
  if (!reviewed) docuskyUnreviewed.set(option, database);
  return option;
}
function labelDocuskyOptions() {
  for (const [option, database] of docuskyUnreviewed) {
    option.textContent = docuskyUnreviewedName(database);
  }
  const failed = docuskySelect.querySelector("option[data-failed]");
  if (failed) failed.textContent = t("source.docusky.catalog_failed");
}
docuskyProfiles.append(docuskyLabel, docuskySelect);
sourceOptions.get("docusky").appendChild(docuskyProfiles);

docuskySelect.addEventListener("change", async () => {
  docuskyBox.value = docuskySelect.value;
  docuskyBox.checked = true;
  updateSource();
  await saveSources();
});
let docuskyCatalogLoaded = false;
function docuskyCatalogFailed() {
  docuskyCatalogLoaded = false;
  if ([...docuskySelect.options].some(option => option.dataset.failed)) return;
  const option = document.createElement("option");
  option.disabled = true;
  option.dataset.failed = "1";
  option.textContent = t("source.docusky.catalog_failed");
  docuskySelect.appendChild(option);
}
async function loadDocuskyDatabases() {
  try {
    const answer = await api().docusky_catalog();
    if (answer.error || !Array.isArray(answer.databases)) {
      docuskyCatalogFailed();
      return;
    }
    const keep = docuskySelect.value;
    docuskySelect.querySelectorAll("option[data-failed]").forEach(option => option.remove());
    for (const entry of answer.databases) {
      if (!entry.source || !entry.database) continue;
      if (entry.database === answer.default) continue;
      const existing = [...docuskySelect.options].find(option => option.value === entry.source);
      if (entry.reviewed) reviewedDocusky.add(entry.database);
      if (existing) {
        if (entry.reviewed) {
          docuskyUnreviewed.delete(existing);
          existing.textContent = entry.database;
        }
        continue;
      }
      docuskyOption(entry.source, entry.database, Boolean(entry.reviewed));
    }
    if ([...docuskySelect.options].some(option => option.value === keep)) {
      docuskySelect.value = keep;
    }
  } catch { docuskyCatalogFailed(); }
}
docuskyBox.addEventListener("change", () => {
  docuskyProfiles.classList.toggle("is-hidden", !docuskyBox.checked);
  if (docuskyBox.checked && !docuskyCatalogLoaded) {
    docuskyCatalogLoaded = true;
    loadDocuskyDatabases();
  }
});
const nrichBox = sourceBoxes[ONLINE.indexOf("nrich")];
const nrichHint = document.getElementById("nrich-hint");
if (nrichBox && nrichHint) {
  nrichBox.addEventListener("change", () => {
    nrichHint.classList.toggle("is-hidden", !nrichBox.checked);
  });
}

// Each local slot keeps its own library, selection and result panel identity.
const localRows = LOCAL_SOURCES.map(code => {
  const row = document.createElement("div"); row.className = "local-source is-hidden";
  const label = document.createElement("label"); label.className = "chip";
  const box = document.createElement("input"); box.type = "checkbox"; box.value = code;
  const title = document.createElement("span"); label.append(box, title);
  const actions = document.createElement("span"); actions.className = "local-actions";
  const load = document.createElement("button"); load.type = "button"; load.className = "open local-load";
  load.addEventListener("click", () => loadLocalSlot(code));
  const choose = document.createElement("button"); choose.type = "button"; choose.className = "open";
  choose.addEventListener("click", () => {
    autoLoadTried.delete(code);
    chooseLocalFolder(code);
  });
  const remove = document.createElement("button"); remove.type = "button"; remove.className = "open local-remove";
  remove.dataset.i18n = "sources.remove";
  remove.addEventListener("click", () => askRemoveLocal(code));
  actions.append(load, choose, remove);
  const detail = document.createElement("p"); detail.className = "local-detail";
  const pathDetails = document.createElement("details"); pathDetails.className = "local-path-details";
  const pathSummary = document.createElement("summary"); pathSummary.dataset.i18n = "local.path_details";
  const path = document.createElement("p"); path.className = "local-path";
  pathDetails.append(pathSummary, path);
  const skipped = document.createElement("details"); skipped.className = "local-skipped is-hidden";
  const skippedSummary = document.createElement("summary"); skippedSummary.dataset.i18n = "library.skipped.summary";
  const skippedText = document.createElement("p"); skippedText.className = "library-skipped";
  skipped.append(skippedSummary, skippedText);
  // Actions follow the folder's details as their own row, in reading and Tab order.
  row.append(label, detail, pathDetails, skipped, actions);
  document.getElementById("local-sources").append(row);
  return { code, row, box, title, load, choose, remove, path, detail, skipped, skippedText, pathDetails };
});

document.getElementById("add-local-folder").addEventListener("click", () => {
  const code = LOCAL_SOURCES.find(code => !localInfo(code)?.configured);
  if (code) chooseLocalFolder(code);
});

const sourceGuide = document.getElementById("source-guide");
const sourceGuideLayout = document.getElementById("source-guide-layout");
const sourceGuideTitle = document.getElementById("source-guide-title");
const sourceGuideBody = document.getElementById("source-guide-body");
const sourceOfficial = document.getElementById("source-guide-official");
const sourceOfficialLink = document.getElementById("source-guide-link");
const NRICH_OFFICIAL = "https://portal.nrich.go.kr/kor/mokganList.do?menuIdx=891";
const SOURCE_OFFICIAL = {
  nrich: NRICH_OFFICIAL,
  cand: "https://tool.hankeidou.jp/cand/kanshi_search1.php",
  kyudb: "https://kyudb.snu.ac.kr/brd/dbHelp.do",
  woodslip: "https://wcd-ihp.ascdc.sinica.edu.tw/woodslip/",
  mokkanko: "https://mokkanko.nabunken.go.jp/ja/",
  ryuoki: "https://ryuoki-archive.jp/ryu-search/",
  uigwe: "https://www.museum.go.kr/uigwe/",
  fosizhi: "https://buddhistinformatics.dila.edu.tw/fosizhi/",
  nrich_epigraphy: "https://portal.nrich.go.kr/kor/ksmUsrList.do?menuIdx=584",
  diary: "https://diary.ugyo.net/",
  waks: "https://waks.aks.ac.kr/etc/guide.aspx",
  regional: "https://record.or.kr/board/help",
  jozen: "https://jodoshuzensho.jp/jozensearch_post/howto/",
  jurin: "https://www2.sal.tohoku.ac.jp/jurin/about.html",
  shinshu: "https://j-soken.jp/cgi-bin/kensaku2.html",
  sinoryukyu: "http://sino-ryukyu.digital.ntu.edu.tw/",
  huidian: "http://cspis.digital.ntu.edu.tw/system.php",
  jicheng: "https://jicheng.tw/tcm/help/search.html",
  sinicacorp: "https://lingcorpus.iis.sinica.edu.tw/ancient/",
};
let sourceOfficialUrl = "";
sourceOfficialLink.addEventListener("click", event => {
  event.preventDefault();
  if (sourceOfficialUrl) openSourceLink(sourceOfficialUrl);
});
// Search-mode help shares the source guide; its keys are defined before
// updateSourceOfficial, which must tell them apart from source codes.
const MODE_HELP = Object.freeze({
  words: Object.freeze({ key: "mode:words", title: "search.single", hint: "search.hint.single", body: "search.hint.single" }),
  pair: Object.freeze({ key: "mode:pair", title: "search.compound", hint: "search.hint.compound", body: "search.hint.compound" }),
  pattern: Object.freeze({ key: "mode:pattern", title: "search.pattern", hint: "search.hint.pattern", body: "search.pattern.guide" }),
});
function modeHelpKey() {
  const current = mode();
  return current === "pair" ? MODE_HELP.pair.key
    : current === "pattern" ? MODE_HELP.pattern.key
    : MODE_HELP.words.key;
}
function modeHelpEntry(code) {
  return code === MODE_HELP.words.key ? MODE_HELP.words
    : code === MODE_HELP.pair.key ? MODE_HELP.pair
    : code === MODE_HELP.pattern.key ? MODE_HELP.pattern
    : null;
}
function updateSourceOfficial(code) {
  if (modeHelpEntry(code)) {
    sourceOfficialUrl = "";
    sourceOfficial.classList.add("is-hidden");
    sourceOfficialLink.removeAttribute("href");
    return;
  }
  sourceOfficialUrl = SOURCE_OFFICIAL[code] || "";
  sourceOfficial.classList.toggle("is-hidden", !sourceOfficialUrl);
  if (sourceOfficialUrl) sourceOfficialLink.href = sourceOfficialUrl;
  else sourceOfficialLink.removeAttribute("href");
}

let sourceGuideCode = "";
// The same database can be listed in both the finder and its region.
// Use the initiating button for placement, expanded state and focus return.
let finderGuideTrigger = null;
function activeGuideTrigger() {
  return finderGuideTrigger || sourceHelpButtons.get(sourceGuideCode);
}
const modeHelpButton = document.getElementById("mode-help");
if (modeHelpButton) {
  modeHelpButton.addEventListener("click", () => showSourceGuide(modeHelpKey()));
  sourceHelpButtons.set(MODE_HELP.words.key, modeHelpButton);
  sourceHelpButtons.set(MODE_HELP.pair.key, modeHelpButton);
  sourceHelpButtons.set(MODE_HELP.pattern.key, modeHelpButton);
  sourceOptions.set(MODE_HELP.words.key, modeHelpButton);
  sourceOptions.set(MODE_HELP.pair.key, modeHelpButton);
  sourceOptions.set(MODE_HELP.pattern.key, modeHelpButton);
}
const GUIDE_HEADINGS = Object.freeze({
  scope: "guide.scope",
  provided: "guide.provided",
  limits: "guide.limits",
  verification: "guide.verification",
  usage: "guide.usage",
});
function sourceGuideSections(code) {
  const prefix = code === "local" ? "library.guide" : `source.${code}.guide`;
  return Object.entries(GUIDE_HEADINGS).flatMap(([category, label]) => {
    const key = `${prefix}.${category}`;
    const text = t(key);
    return text === key ? [] : [{ category, label: t(label), text }];
  });
}
function renderSourceGuideBody(code) {
  const sections = sourceGuideSections(code);
  if (!sections.length) {
    // An older catalog can still explain its source without exposing raw keys.
    sourceGuideBody.textContent = code === "local" ? t("library.help") : t(`source.${code}.note`);
    return;
  }
  sourceGuideBody.replaceChildren(...sections.map(({ category, label, text }) => {
    const section = document.createElement("section");
    section.className = "source-guide-section";
    section.dataset.category = category;
    const heading = document.createElement("h5");
    heading.textContent = label;
    const paragraphs = text.split("\n\n").map(value => {
      const paragraph = document.createElement("p");
      paragraph.textContent = value;
      return paragraph;
    });
    section.append(heading, ...paragraphs);
    return section;
  }));
}
function renderModeGuideBody(key) {
  const text = t(key);
  if (!text.includes("\n\n")) {
    sourceGuideBody.replaceChildren();
    sourceGuideBody.textContent = text;
    return;
  }
  const paragraphs = text.split("\n\n").map(value => {
    const paragraph = document.createElement("p");
    paragraph.textContent = value;
    return paragraph;
  });
  sourceGuideBody.replaceChildren(...paragraphs);
}
function updateModeHelpButton() {
  if (!modeHelpButton) return;
  const entry = modeHelpEntry(modeHelpKey());
  modeHelpButton.setAttribute("aria-label", t(entry.hint));
  modeHelpButton.setAttribute("title", t(entry.hint));
  modeHelpButton.setAttribute("aria-expanded", String(sourceGuideCode === entry.key));
}
function refreshSourceGuide() {
  if (sourceGuideCode && modeHelpEntry(sourceGuideCode) && modeHelpButton) {
    sourceGuideCode = modeHelpKey();
  }
  for (const [code, button] of sourceHelpButtons) {
    if (modeHelpEntry(code)) continue;
    button.setAttribute("aria-label", code === "local" ? t("library.help.summary")
      : t("source.help_for", { source: t(`source.${code}`) }));
    button.setAttribute("aria-expanded", String(code === sourceGuideCode && !finderGuideTrigger));
  }
  updateModeHelpButton();
  if (!sourceGuideCode) return;
  const activeMode = modeHelpEntry(sourceGuideCode);
  if (activeMode) {
    sourceGuideTitle.textContent = t(activeMode.title);
    renderModeGuideBody(activeMode.body);
    updateSourceOfficial(sourceGuideCode);
    return;
  }
  const code = sourceGuideCode;
  sourceGuideTitle.textContent = code === "local" ? t("library.help.summary") : t(`source.${code}`);
  renderSourceGuideBody(code);
  updateSourceOfficial(code);
}

function placeSourceGuide() {
  if (!sourceGuideCode) return;
  const button = activeGuideTrigger();
  let trigger = button.getBoundingClientRect();
  if (trigger.bottom < 0 || trigger.top > window.innerHeight) {
    button.scrollIntoView({ block: "nearest" });
    trigger = button.getBoundingClientRect();
  }
  const owner = (finderGuideTrigger || sourceOptions.get(sourceGuideCode)).getBoundingClientRect();
  const viewport = window.visualViewport;
  const bounds = { x: viewport?.offsetLeft || 0, y: viewport?.offsetTop || 0,
    width: viewport?.width || window.innerWidth, height: viewport?.height || window.innerHeight };
  const gutter = 12, gap = 8;
  const room = Math.max(1, bounds.width - gutter * 2);
  const font = parseFloat(getComputedStyle(sourceGuide).fontSize) || 14;
  const width = Math.min(room, Math.max(owner.width, Math.min(bounds.width * .42, font * 44)));
  const left = Math.max(bounds.x + gutter, Math.min(owner.left, bounds.x + bounds.width - gutter - width));
  sourceGuide.style.width = `${width}px`;
  sourceGuide.style.maxHeight = `${Math.max(1, bounds.height - gutter * 2)}px`;
  const desired = sourceGuide.getBoundingClientRect().height;
  const below = bounds.y + bounds.height - gutter - trigger.bottom - gap;
  const above = trigger.top - bounds.y - gutter - gap;
  let top, height = desired;
  if (desired <= below) top = trigger.bottom + gap;
  else if (desired <= above) top = trigger.top - gap - desired;
  else if (Math.max(above, below) >= Math.min(desired, font * 12)) {
    height = Math.max(above, below);
    top = below >= above ? trigger.bottom + gap : bounds.y + gutter;
  } else {
    // A short window needs usable reading space, not a tiny anchored sliver.
    // Keep this overlay out of flow even when it must overlap its trigger.
    top = Math.max(bounds.y + gutter, Math.min(trigger.bottom + gap, bounds.y + bounds.height - gutter - desired));
  }
  height = Math.min(height, Math.max(1, bounds.height - gutter * 2));
  top = Math.max(bounds.y + gutter, Math.min(top, bounds.y + bounds.height - gutter - height));
  sourceGuide.style.maxHeight = `${height}px`;
  sourceGuide.style.left = `${left}px`;
  sourceGuide.style.top = `${top}px`;
}

function mountSourceGuide(code) {
  const modeHelp = modeHelpEntry(code);
  const host = modeHelp ? document.body : sourceGuideLayout;
  sourceGuideTitle.setAttribute("aria-level", modeHelp ? "3" : "4");
  if (sourceGuide.parentElement !== host) host.appendChild(sourceGuide);
}

let sourceGuidePlacementFrame = 0;
function scheduleSourceGuidePlacement() {
  if (!sourceGuideCode) return;
  if (typeof requestAnimationFrame !== "function") { placeSourceGuide(); return; }
  if (sourceGuidePlacementFrame) return;
  sourceGuidePlacementFrame = requestAnimationFrame(() => {
    sourceGuidePlacementFrame = 0;
    placeSourceGuide();
  });
}

function closeSourceGuide({ restoreFocus = true } = {}) {
  if (!sourceGuideCode) return false;
  if (sourceGuidePlacementFrame && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(sourceGuidePlacementFrame);
  }
  sourceGuidePlacementFrame = 0;
  const trigger = activeGuideTrigger();
  finderGuideTrigger?.setAttribute("aria-expanded", "false");
  finderGuideTrigger = null;
  sourceGuideCode = "";
  if (typeof sourceGuide.hidePopover === "function" && sourceGuide.matches(":popover-open")) sourceGuide.hidePopover();
  sourceGuide.classList.add("is-hidden");
  if (sourceGuide.parentElement !== sourceGuideLayout) sourceGuideLayout.appendChild(sourceGuide);
  refreshSourceGuide();
  if (restoreFocus) trigger.focus({ preventScroll: true });
  return true;
}

function showSourceGuide(code, finderButton = null) {
  if (!sourceHelpButtons.has(code)) return;
  if (sourceGuideCode === code && finderGuideTrigger === finderButton) { closeSourceGuide(); return; }
  if (sourceGuideCode) closeSourceGuide({ restoreFocus: false });
  finderGuideTrigger = finderButton;
  finderGuideTrigger?.setAttribute("aria-expanded", "true");
  sourceGuideCode = code;
  mountSourceGuide(code);
  sourceGuide.classList.remove("is-hidden");
  refreshSourceGuide();
  sourceGuideTitle.parentElement.scrollTop = 0;
  if (typeof sourceGuide.showPopover === "function") {
    if (!sourceGuide.matches(":popover-open")) sourceGuide.showPopover({ source: activeGuideTrigger() });
  } else sourceGuide.removeAttribute("popover");
  placeSourceGuide();
  // Focus the popover container rather than the heading that appears after the
  // close button in DOM order, so the first Tab lands on #source-guide-close.
  sourceGuide.focus({ preventScroll: true });
}
document.getElementById("source-guide-close").addEventListener("click", () => closeSourceGuide());
sourceGuide.addEventListener("focusout", event => {
  if (!sourceGuideCode || !event.relatedTarget || sourceGuide.contains(event.relatedTarget)) return;
  // Pressing a help button focuses it before its click toggles or switches the
  // guide; closing here would make that click reopen the guide.
  if (event.relatedTarget.closest?.(".source-help")) return;
  closeSourceGuide({ restoreFocus: false });
});
document.addEventListener("pointerdown", event => {
  if (!sourceGuideCode || sourceGuide.contains(event.target) || event.target.closest(".source-help")) return;
  closeSourceGuide({ restoreFocus: false });
});
window.addEventListener("resize", scheduleSourceGuidePlacement, { passive: true });
window.visualViewport?.addEventListener("resize", scheduleSourceGuidePlacement, { passive: true });
window.visualViewport?.addEventListener("scroll", scheduleSourceGuidePlacement, { passive: true });
document.addEventListener("scroll", event => {
  if (!sourceGuideCode || sourceGuide.contains(event.target)) return;
  const rect = activeGuideTrigger().getBoundingClientRect();
  if (rect.bottom < 0 || rect.top > window.innerHeight) closeSourceGuide({ restoreFocus: false });
  else scheduleSourceGuidePlacement();
}, { capture: true, passive: true });
function allSourceBoxes() { return [...localRows.map(row => row.box), ...sourceBoxes]; }
function sources() { return allSourceBoxes().filter(box => box.checked).map(box => box.value); }
function selectedLocalReady(code) {
  const info = localInfo(code);
  return Boolean(info?.configured && !info.load_error);
}
function hasUsableSources() {
  return sources().some(code => LOCAL_SOURCES.includes(code) ? selectedLocalReady(code) : true);
}
// A folded group must not hide a choice made elsewhere, such as a restored
// selection or the work finder. Only a new choice opens it, so a group the
// reader folds stays folded and reports its number of selected sources.
function updateSourceRegions() {
  for (const region of sourceRegions) {
    const codes = region.sources.filter(code => sourceBoxes[ONLINE.indexOf(code)].checked);
    // Restoring another selection can swap one source for another, so compare
    // which sources are chosen and not how many.
    if (codes.some(code => !region.chosen.includes(code))) region.section.open = true;
    region.chosen = codes;
    const chosen = codes.length;
    region.selected.classList.toggle("is-hidden", !chosen);
    region.selected.dataset.i18n = "sources.region_selected";
    region.selected.dataset.i18nVars = JSON.stringify({ n: chosen });
    region.selected.textContent = t("sources.region_selected", { n: numberText(chosen) });
  }
}
// Focus cannot enter a folded group.
function focusSource(control) {
  const region = control?.closest?.(".source-region");
  if (region) region.open = true;
  control?.focus();
}
function updateWelcome() {
  const help = document.getElementById("welcome-help");
  help.classList.toggle("is-hidden", hasUsableSources());
}
// Disabling or hiding a focused control drops keyboard focus to the page. The
// control gets it back when it can be used again, unless focus has moved on. A
// finished search hides Stop, so its focus goes to the search button.
let heldFocus = null;
function holdFocus(before) {
  const usable = node => node.isConnected && !node.disabled && !node.closest(".is-hidden");
  if (before && before !== document.body && !usable(before)) heldFocus = before;
  if (!heldFocus) return;
  const active = document.activeElement;
  if (active && active !== document.body && active !== heldFocus) { heldFocus = null; return; }
  const stopped = heldFocus.id === "search-stop" && heldFocus.classList.contains("is-hidden");
  const target = stopped ? document.querySelector("#search .go") : heldFocus;
  if (!target.isConnected) heldFocus = null;
  else if (usable(target)) { heldFocus = null; target.focus(); }
}
function updateSource() {
  const focused = document.activeElement;
  const chosen = sources();
  allSourceBoxes().forEach(box => {
    const missing = LOCAL_SOURCES.includes(box.value) && !selectedLocalReady(box.value);
    if (missing && box.checked) box.checked = false;
    box.disabled = savingSources || missing || (!box.checked && chosen.length >= MAX_SOURCES);
  });
  updateSourceRegions();
  showLocalControls();
  shipsControls.classList.toggle("is-hidden", !shipsBox.checked);
  kyudbControls.classList.toggle("is-hidden", !kyudbBox.checked);
  ryuokiControls.classList.toggle("is-hidden", !ryuokiBox.checked);
  sinicacorpControls.classList.toggle("is-hidden", !sinicacorpBox.checked);
  for (const { box, controls } of httpControls.values()) {
    controls.classList.toggle("is-hidden", !box.checked);
  }
  docuskyProfiles.classList.toggle("is-hidden", !docuskyBox.checked);
  if (historydbControls) {
    historydbControls.classList.toggle("is-hidden", !historydbBox.checked);
  }
  if (nahfControls) {
    nahfControls.classList.toggle("is-hidden", !nahfBox.checked);
    if (nahfBox.checked && !nahfCatalogLoaded && !nahfLoading) loadNahfItems();
  }
  if (nrichBox && nrichHint) nrichHint.classList.toggle("is-hidden", !nrichBox.checked);
  updateWelcome();
  updateSelectionNotice();
  updateSearchScope();
  syncSourceChoiceReason();
  syncSearchButton();
  if (typeof holdFocus === "function") holdFocus(focused);
}
const homeButton = document.getElementById("home");
homeButton.addEventListener("click", () => showView("search"));
document.querySelectorAll(".top-nav [data-view]").forEach(button => {
  button.addEventListener("click", () => showView(button.dataset.view));
});
document.getElementById("import-originals").addEventListener("click", () => showImportProviders(true));
document.getElementById("import-word").addEventListener("click", async () => {
  if (isLocalBusy()) return;
  try {
    if (!await ensureTargetFolder("settings-status")) return;
    await runRelease(t("word.background"), () => api().import_word(t("word.filetype"), library.folder), "");
  } catch { settingsError({ error: "network" }); }
});
document.getElementById("import-providers-back")?.addEventListener("click", () => showImportProviders(false));
document.getElementById("sources-import-route")?.addEventListener("click", () => showView("import"));
let topFrame = null;
const reserveTop = () => {
  if (topFrame !== null) return;
  topFrame = requestAnimationFrame(() => {
    topFrame = null;
    const topEl = document.querySelector(".top");
    if (!topEl) return;
    const height = getComputedStyle(topEl).position === "static" ? 0 : Math.ceil(topEl.getBoundingClientRect().height);
    const space = `${height + 12}px`;
    const style = document.documentElement.style;
    if (style.getPropertyValue("--top-h") !== `${height}px`)
      style.setProperty("--top-h", `${height}px`);
    if (style.getPropertyValue("--top-space") !== space) style.setProperty("--top-space", space);
  });
};
const topHeader = document.querySelector(".top");
if (topHeader) {
  if (typeof ResizeObserver === "function") new ResizeObserver(reserveTop).observe(topHeader);
  else window.addEventListener("resize", reserveTop);
  reserveTop();
}
// A sticky notice covers the top of its scroll area. The area reserves the
// notice's height, or a control reached with Shift+Tab stops behind it.
for (const [selector, property] of [
  ["#sources-selection-notice", "--source-notice-space"],
  ["#review-dialog .review-notice", "--review-notice-space"],
]) {
  const notice = document.querySelector(selector);
  if (!notice || typeof ResizeObserver !== "function") continue;
  new ResizeObserver(() => requestAnimationFrame(() => {
    document.documentElement.style.setProperty(property, `${Math.ceil(notice.getBoundingClientRect().height)}px`);
  })).observe(notice);
}
allSourceBoxes().forEach(box => box.addEventListener("change", async () => {
  updateSource();
  updateSelectionNotice();
  await saveSources();
}));
let searchVersion = 0;
// One search at a time: the bridge calls cannot be cancelled, and a second run
// would spend another source's request budget while the first still answers.
let searchBusy = false;
let normBusy = false;
// The run token owns one submitted search: its entries, pending replies, stop
// acknowledgement and finalizer. A finished run stays here so a retry can
// reuse the same lifecycle and original request.
let activeRun = null;
let terminalStatusKey = "";
let exportStatusState = null;
function setExportStatus(messageOrKey, state = null) {
  exportStatusState = state;
  const status = typeof document.getElementById === "function" ? document.getElementById("export-status") : null;
  if (!status) return;
  const text = messageOrKey || "";
  if (typeof setLiveStatusText === "function") {
    setLiveStatusText(status, text, { reannounce: Boolean(text) });
  } else {
    status.textContent = text;
  }
  status.classList.toggle("is-error", Boolean(state?.isError));
}
// The state keeps the bridge's raw values (numbers in vars are counts, count
// picks the plural form) and is worded here, both when it is set and after a
// language change. Formatting vars before storing them would keep the first
// language's plural form and digit grouping after a switch.
function exportStatusText(state) {
  if (state.type === "error") return errorText(state.code, state.payload);
  const vars = state.vars || {};
  return t(state.key, numberVars(vars, ...Object.keys(vars)), state.count);
}
function syncExportStatus() {
  if (!exportStatusState) return;
  if (exportStatusState.type === "error" || exportStatusState.type === "key") {
    setExportStatus(exportStatusText(exportStatusState), exportStatusState);
  }
}
let pendingExportOverwrite = null;
let resolveExportOverwrite = null;
function syncExportOverwriteDialog() {
  if (!pendingExportOverwrite) return;
  const msg = typeof document.getElementById === "function" ? document.getElementById("export-overwrite-message") : null;
  if (msg) msg.textContent = t(pendingExportOverwrite.prompt, { path: pendingExportOverwrite.path });
}
function askExportOverwrite(path, { withMetadata = false } = {}) {
  pendingExportOverwrite = {
    path: String(path || ""),
    prompt: withMetadata ? "export.overwrite_prompt" : "export.overwrite_single",
  };
  syncExportOverwriteDialog();
  const dialog = typeof document.getElementById === "function" ? document.getElementById("export-overwrite-dialog") : null;
  if (!dialog || typeof dialog.showModal !== "function") {
    pendingExportOverwrite = null;
    return Promise.resolve(false);
  }
  return new Promise(resolve => {
    resolveExportOverwrite = confirmed => {
      resolveExportOverwrite = null;
      pendingExportOverwrite = null;
      resolve(Boolean(confirmed));
    };
    dialog.showModal();
  });
}
document.getElementById("export-overwrite-confirm")?.addEventListener("click", () => {
  const resolve = resolveExportOverwrite;
  if (resolve) resolve(true);
  document.getElementById("export-overwrite-dialog")?.close("confirm");
});
document.getElementById("export-overwrite-dialog")?.addEventListener("close", () => {
  const resolve = resolveExportOverwrite;
  if (resolve) resolve(false);
});

let patternFile = null;
function syncPatternFile() {
  const chip = typeof document.getElementById === "function" ? document.getElementById("pattern-file-chip") : null;
  const label = typeof document.getElementById === "function" ? document.getElementById("pattern-file-label") : null;
  const note = typeof document.getElementById === "function" ? document.getElementById("pattern-file-note") : null;
  const formEl = typeof document.getElementById === "function" ? document.getElementById("search") : null;
  formEl?.classList?.toggle?.("is-pattern-file", Boolean(patternFile));
  if (note) {
    const text = patternFile ? t("search.pattern.file_active") : "";
    if (note.textContent !== text) note.textContent = text;
  }
  if (!chip || !label) return;
  if (patternFile) {
    label.textContent = t("search.pattern.file_badge", { name: patternFile.name, count: numberText(patternFile.count) }, patternFile.count);
    chip.classList.remove("is-hidden");
  } else {
    label.textContent = "";
    chip.classList.add("is-hidden");
  }
}
function clearPatternFileState({ notify = true } = {}) {
  const token = patternFile?.token || "";
  patternFile = null;
  syncPatternFile();
  if (notify && token) api().clear_pattern_file?.(token)?.catch?.(() => {});
}

let nextPatternStepId = 0;
function patternSlotName(index) {
  return index < 26 ? String.fromCharCode(65 + index) : "S" + (index + 1);
}
function patternStepId(step) {
  if (!step || !step.dataset) return "";
  if (!step.dataset.stepId) {
    while (typeof document.querySelector === "function"
      && document.querySelector(`#pattern-builder-steps .pattern-step[data-step-id="step-${nextPatternStepId}"]`)) {
      nextPatternStepId += 1;
    }
    step.dataset.stepId = `step-${nextPatternStepId++}`;
  }
  return step.dataset.stepId;
}
function parsePatternFixedInput(raw) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return { value: "" };
  if (trimmed.includes("|")) {
    const parts = trimmed.split("|").map(part => part.trim());
    if (parts.length < 2 || parts.some(part => !part || /[\s{}()|@]/.test(part))) {
      return { errorKey: "search.pattern.err_invalid_chars" };
    }
    return { value: "(" + parts.join("|") + ")" };
  }
  if (/[\s{}()@]/.test(trimmed)) return { errorKey: "search.pattern.err_invalid_chars" };
  return { value: trimmed };
}
function parsePatternGapInput(minEl, maxEl) {
  // The browser exposes partially typed numbers as blank values.
  if (minEl?.validity?.badInput) return { errorKey: "search.pattern.err_gap_range", field: minEl };
  if (maxEl?.validity?.badInput) return { errorKey: "search.pattern.err_gap_range", field: maxEl };
  const minRaw = String(minEl?.value ?? "").trim();
  const maxRaw = String(maxEl?.value ?? "").trim();
  if (!minRaw && !maxRaw) return { slot: null };
  if (maxRaw === "0" && (!minRaw || minRaw === "0")) return { slot: null };
  if (minRaw === "0" && !maxRaw) return { slot: null };
  const minVal = minRaw ? Number(minRaw) : 1;
  const maxVal = maxRaw ? Number(maxRaw) : NaN;
  if (!Number.isInteger(minVal) || minVal < 1) {
    return { errorKey: "search.pattern.err_gap_range", field: minEl };
  }
  if (!Number.isInteger(maxVal) || maxVal < minVal) {
    return { errorKey: "search.pattern.err_gap_range", field: maxEl };
  }
  return { slot: { min: minVal, max: maxVal } };
}
function parsePatternExclusions(raw) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return { nots: [] };
  const tokens = trimmed.split(/[\s,|]+/).filter(Boolean);
  if (tokens.some(token => /[{}()|@]/.test(token))) {
    return { errorKey: "search.pattern.err_invalid_chars" };
  }
  return { nots: tokens };
}
function buildPatternExpression() {
  const stepsEl = typeof document.getElementById === "function" ? document.getElementById("pattern-builder-steps") : null;
  if (!stepsEl) return { errorKey: "error.empty" };
  const exclByStepId = new Map();
  if (typeof document.querySelectorAll === "function") {
    document.querySelectorAll("#pattern-exclusions .pattern-exclusion-input").forEach(input => {
      if (input.dataset?.stepId) exclByStepId.set(input.dataset.stepId, input);
    });
  }
  const steps = [...stepsEl.querySelectorAll(".pattern-step")];
  const parsedSteps = steps.map((step, index) => {
    const termEl = step.querySelector(".pattern-term-input");
    const minEl = step.querySelector(".pattern-gap-min");
    const maxEl = step.querySelector(".pattern-gap-max");
    const stepId = step.dataset?.stepId || "";
    const exclEl = (stepId && exclByStepId.get(stepId)) || document.getElementById(`pattern-exclusion-${index}`);
    return {
      index,
      stepId,
      termEl,
      termRaw: termEl?.value || "",
      minEl,
      maxEl,
      exclEl,
      exclRaw: exclEl?.value || "",
    };
  });
  if (!parsedSteps.length || !parsedSteps[0].termRaw.trim()) {
    return { errorKey: "error.empty", field: parsedSteps[0]?.termEl || null };
  }
  let lastFilled = 0;
  for (let i = 0; i < parsedSteps.length; i++) {
    if (parsedSteps[i].termRaw.trim()) lastFilled = i;
  }
  for (let i = 1; i < lastFilled; i++) {
    if (!parsedSteps[i].termRaw.trim()) {
      return {
        errorKey: "search.pattern.err_empty_middle",
        errorVars: { n: i + 1 },
        field: parsedSteps[i].termEl,
      };
    }
  }
  const tokens = [];
  for (let i = 0; i <= lastFilled; i++) {
    const step = parsedSteps[i];
    const fixed = parsePatternFixedInput(step.termRaw);
    if (fixed.errorKey) return { errorKey: fixed.errorKey, field: step.termEl };
    tokens.push(fixed.value);
    const gap = parsePatternGapInput(step.minEl, step.maxEl);
    if (gap.errorKey) return { errorKey: gap.errorKey, field: gap.field };
    const excl = parsePatternExclusions(step.exclRaw);
    if (excl.errorKey) return { errorKey: excl.errorKey, field: step.exclEl };
    const name = patternSlotName(i);
    if (gap.slot) {
      const notSuffix = excl.nots.map(literal => ` not ${literal}`).join("");
      tokens.push(`{${name}:${gap.slot.min}..${gap.slot.max}${notSuffix}}`);
    } else if (excl.nots.length) {
      return {
        errorKey: "search.pattern.err_exclusion_needs_gap",
        errorVars: { slot: name },
        field: step.minEl || step.exclEl,
      };
    }
  }
  for (let i = lastFilled + 1; i < parsedSteps.length; i++) {
    const step = parsedSteps[i];
    const gap = parsePatternGapInput(step.minEl, step.maxEl);
    if (gap.errorKey) return { errorKey: gap.errorKey, field: gap.field };
    const excl = parsePatternExclusions(step.exclRaw);
    if (excl.errorKey) return { errorKey: excl.errorKey, field: step.exclEl };
    if (gap.slot || excl.nots.length) {
      return {
        errorKey: "search.pattern.err_empty_middle",
        errorVars: { n: i + 1 },
        field: step.termEl || (gap.slot ? step.minEl : step.exclEl),
      };
    }
  }
  const scopeEl = document.getElementById("pattern-scope");
  const scope = scopeEl?.value || "sentence";
  if (scope === "clause") {
    tokens.push("@clause");
  } else if (scope === "window") {
    const winEl = document.getElementById("pattern-window");
    const size = Number((winEl?.value ?? "").trim());
    if (!Number.isInteger(size) || size < 1) {
      return { errorKey: "search.pattern.err_window", field: winEl };
    }
    tokens.push(`@window:${size}`);
  } else {
    tokens.push("@sentence");
  }
  return { expression: tokens.join(" ") };
}
function syncPatternExclusionCount() {
  const btn = typeof document.getElementById === "function" ? document.getElementById("pattern-toggle-exclusions") : null;
  const badge = typeof document.getElementById === "function" ? document.getElementById("pattern-exclusion-count") : null;
  if (!btn || !badge || typeof document.querySelectorAll !== "function") return;
  let active = 0;
  document.querySelectorAll("#pattern-exclusions .pattern-exclusion-input").forEach(input => {
    if (String(input.value || "").trim()) active += 1;
  });
  badge.textContent = active > 0 ? String(active) : "";
  badge.classList.toggle("is-hidden", active === 0);
  btn.classList?.toggle?.("has-active", active > 0);
}
function setSearchFieldInvalid(field, invalid) {
  if (!field) return;
  if (invalid) field.setAttribute?.("aria-invalid", "true");
  else field.removeAttribute?.("aria-invalid");
  const ids = new Set((field.getAttribute?.("aria-describedby") || "").split(/\s+/).filter(Boolean));
  if (invalid) ids.add("search-validation-detail");
  else if (!ids.delete("search-validation-detail")) return;
  if (ids.size) field.setAttribute?.("aria-describedby", [...ids].join(" "));
  else field.removeAttribute?.("aria-describedby");
}
function clearSearchValidation() {
  form.querySelectorAll('[aria-invalid="true"]').forEach(field => setSearchFieldInvalid(field, false));
}
function clearSearchInput(input) {
  if (!input) return;
  input.value = "";
  setSearchFieldInvalid(input, false);
  if (typeof Event === "function" && typeof input.dispatchEvent === "function") {
    input.dispatchEvent(new Event("input", { bubbles: true }));
  } else if (typeof patternFile !== "undefined" && patternFile && input.closest?.("#view-search .boxes.pattern, #view-search .pattern-options")) {
    clearPatternFileState();
  }
  input.focus?.();
}
function syncPatternScopeWindow() {
  const scope = typeof document.getElementById === "function" ? document.getElementById("pattern-scope")?.value : "sentence";
  const winEl = typeof document.getElementById === "function" ? document.getElementById("pattern-window") : null;
  if (!winEl) return;
  winEl.classList.toggle("is-hidden", scope !== "window");
}
function syncPatternBuilderControls() {
  const stepsEl = typeof document.getElementById === "function" ? document.getElementById("pattern-builder-steps") : null;
  const exclContainer = typeof document.getElementById === "function" ? document.getElementById("pattern-exclusions") : null;
  if (!stepsEl) return;
  const existingExcl = new Map();
  if (exclContainer) {
    exclContainer.querySelectorAll(".pattern-exclusion-input").forEach(input => {
      const key = input.dataset?.stepId || (input.dataset?.stepIndex !== undefined ? `idx-${input.dataset.stepIndex}` : "");
      if (key) existingExcl.set(key, input.value);
    });
  }
  const steps = [...stepsEl.querySelectorAll(".pattern-step")];
  const exclNodes = [];
  steps.forEach((step, index) => {
    const stepId = patternStepId(step);
    step.dataset.stepIndex = String(index);
    const num = index + 1;
    const slot = patternSlotName(index);
    const varsTerm = JSON.stringify({ n: num });
    const varsSlot = JSON.stringify({ slot });
    const termField = step.querySelector(".pattern-term-field");
    const termLabel = termField?.querySelector("label");
    const termInput = step.querySelector(".pattern-term-input");
    if (termInput) {
      termInput.id = `pattern-term-${index}`;
      termInput.dataset.i18nAria = "search.pattern.term_label";
      termInput.dataset.i18nVars = varsTerm;
      termInput.setAttribute("aria-label", t("search.pattern.term_label", { n: num }));
      termInput.placeholder = t("search.pattern.term_placeholder");
      termInput.title = t("search.hint.pattern");
    }
    if (termLabel) {
      termLabel.htmlFor = `pattern-term-${index}`;
      termLabel.dataset.i18n = "search.pattern.term_label";
      termLabel.dataset.i18nVars = varsTerm;
      termLabel.textContent = t("search.pattern.term_label", { n: num });
    }
    const gapField = step.querySelector(".pattern-gap-field");
    const gapLabel = gapField?.querySelector("label");
    const minInput = step.querySelector(".pattern-gap-min");
    const maxInput = step.querySelector(".pattern-gap-max");
    if (minInput) {
      minInput.id = `pattern-gap-min-${index}`;
      minInput.dataset.i18nAria = "search.pattern.gap_min_aria";
      minInput.dataset.i18nVars = varsSlot;
      minInput.setAttribute("aria-label", t("search.pattern.gap_min_aria", { slot }));
    }
    if (maxInput) {
      maxInput.id = `pattern-gap-max-${index}`;
      maxInput.dataset.i18nAria = "search.pattern.gap_max_aria";
      maxInput.dataset.i18nVars = varsSlot;
      maxInput.setAttribute("aria-label", t("search.pattern.gap_max_aria", { slot }));
    }
    if (gapLabel) {
      gapLabel.htmlFor = `pattern-gap-min-${index}`;
      gapLabel.dataset.i18n = "search.pattern.gap_label";
      gapLabel.dataset.i18nVars = varsSlot;
      gapLabel.textContent = t("search.pattern.gap_label", { slot });
    }
    const removeBtn = step.querySelector(".pattern-step-remove");
    if (removeBtn) {
      removeBtn.setAttribute("aria-label", t("search.pattern.remove_step", { n: num }));
    }
    if (exclContainer) {
      const wrap = document.createElement("span");
      wrap.className = "field pattern-exclusion-field";
      const label = document.createElement("label");
      label.htmlFor = `pattern-exclusion-${index}`;
      label.textContent = t("search.pattern.exclusion_label", { slot });
      const input = document.createElement("input");
      input.id = `pattern-exclusion-${index}`;
      input.className = "pattern-exclusion-input";
      input.autocomplete = "off";
      input.dataset.stepId = stepId;
      input.dataset.stepIndex = String(index);
      input.value = existingExcl.get(stepId) ?? existingExcl.get(`idx-${index}`) ?? "";
      input.placeholder = t("search.pattern.exclusion_placeholder");
      input.setAttribute("aria-label", t("search.pattern.exclusion_label", { slot }));
      wrap.append(label, input);
      exclNodes.push(wrap);
    }
  });
  if (exclContainer) exclContainer.replaceChildren(...exclNodes);
  syncPatternExclusionCount();
}
function addPatternStep({ focus = true } = {}) {
  const stepsEl = document.getElementById("pattern-builder-steps");
  if (!stepsEl) return null;
  const index = stepsEl.querySelectorAll(".pattern-step").length;
  const step = document.createElement("div");
  step.className = "pattern-step";
  patternStepId(step);
  step.dataset.stepIndex = String(index);

  const termField = document.createElement("span");
  termField.className = "field pattern-term-field";
  const termLabel = document.createElement("label");
  const inputWrap = document.createElement("span");
  inputWrap.className = "input-wrap";
  const termInput = document.createElement("input");
  termInput.className = "pattern-term-input";
  termInput.autocomplete = "off";
  termInput.setAttribute("aria-describedby", "search-help");
  const clearBtn = document.createElement("button");
  clearBtn.type = "button";
  clearBtn.className = "clear";
  clearBtn.textContent = "✕";
  // The marker lets translate() relabel this button on a language switch, as
  // it does the static clear buttons in index.html; without it the label stays
  // in the language that was active when the step was built.
  clearBtn.dataset.i18nAria = "search.clear";
  clearBtn.setAttribute("aria-label", t("search.clear"));
  clearBtn.addEventListener("click", () => {
    clearSearchInput(termInput);
  });
  inputWrap.append(termInput, clearBtn);
  termField.append(termLabel, inputWrap);

  const gapField = document.createElement("span");
  gapField.className = "field pattern-gap-field";
  const gapLabel = document.createElement("label");
  const gapInputs = document.createElement("span");
  gapInputs.className = "pattern-gap-inputs";
  const minInput = document.createElement("input");
  minInput.className = "pattern-gap-min";
  minInput.type = "number";
  minInput.min = "0";
  minInput.step = "1";
  minInput.placeholder = "1";
  minInput.inputMode = "numeric";
  const sep = document.createElement("span");
  sep.className = "pattern-gap-sep";
  sep.dataset.i18n = "search.pattern.gap_range_sep";
  sep.textContent = t("search.pattern.gap_range_sep");
  const maxInput = document.createElement("input");
  maxInput.className = "pattern-gap-max";
  maxInput.type = "number";
  maxInput.min = "0";
  maxInput.step = "1";
  maxInput.placeholder = "20";
  maxInput.inputMode = "numeric";
  gapInputs.append(minInput, sep, maxInput);
  gapField.append(gapLabel, gapInputs);

  step.append(termField, gapField);
  if (index >= 2) {
    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "pattern-step-remove";
    removeBtn.textContent = "✕";
    removeBtn.addEventListener("click", () => {
      const neighbor = step.contains(document.activeElement)
        ? (step.nextElementSibling || step.previousElementSibling)?.querySelector(".pattern-term-input")
        : null;
      step.remove();
      syncPatternBuilderControls();
      if (patternFile) clearPatternFileState();
      neighbor?.focus();
    });
    step.append(removeBtn);
  }
  stepsEl.appendChild(step);
  syncPatternBuilderControls();
  if (focus) termInput.focus();
  return step;
}

let workFinderCatalog = [];
function renderWorkFinder() {
  const select = typeof document.getElementById === "function" ? document.getElementById("work-finder-select") : null;
  if (!select) return;
  const previous = select.value;
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = t("work_finder.placeholder");
  const items = [placeholder];
  const groups = new Map();
  for (const work of workFinderCatalog) {
    const option = document.createElement("option");
    option.value = work.id;
    option.textContent = t(work.title_key);
    if (work.category_key) {
      let group = groups.get(work.category_key);
      if (!group) {
        group = document.createElement("optgroup");
        group.label = t(work.category_key);
        groups.set(work.category_key, group);
        items.push(group);
      }
      group.appendChild(option);
    } else {
      items.push(option);
    }
  }
  select.replaceChildren(...items);
  if (previous && workFinderCatalog.some(work => work.id === previous)) {
    select.value = previous;
  }
  renderWorkFinderDetail();
}
function renderWorkFinderDetail() {
  if (finderGuideTrigger) closeSourceGuide({ restoreFocus: false });
  const select = document.getElementById("work-finder-select");
  const cardEl = document.getElementById("work-finder-card");
  if (!select || !cardEl) return;
  const work = workFinderCatalog.find(item => item.id === select.value);
  if (!work) {
    cardEl.classList.add("is-hidden");
    return;
  }
  document.getElementById("work-finder-title").textContent = t(work.title_key);
  document.getElementById("work-finder-summary").textContent = t(work.summary_key);
  const groups = document.getElementById("work-finder-groups");
  const built = [];

  const onlineGroup = document.createElement("div");
  onlineGroup.className = "work-finder-group";
  const onlineHeading = document.createElement("h5");
  onlineHeading.textContent = t("work_finder.online_heading");
  onlineGroup.appendChild(onlineHeading);
  if (Array.isArray(work.online) && work.online.length) {
    const list = document.createElement("ul");
    list.className = "work-finder-items";
    for (const match of work.online) {
      const li = document.createElement("li");
      li.className = "work-finder-item";
      const text = document.createElement("span");
      text.className = "work-finder-item-text";
      const title = document.createElement("span");
      title.className = "work-finder-item-title";
      const srcKey = "source." + match.source;
      title.textContent = t(srcKey);
      const note = document.createElement("span");
      note.className = "work-finder-item-note";
      note.textContent = t(match.note_key);
      const actions = document.createElement("span");
      actions.className = "work-finder-item-actions";
      const selectBtn = document.createElement("button");
      selectBtn.type = "button";
      selectBtn.className = "open";
      selectBtn.textContent = t("work_finder.select_db");
      selectBtn.setAttribute("aria-label", t("local.folder_action", { name: title.textContent, action: selectBtn.textContent }));
      selectBtn.addEventListener("click", () => { void selectWorkFinderOnline(match); });
      const guideBtn = document.createElement("button");
      guideBtn.type = "button";
      guideBtn.className = "source-help";
      guideBtn.title = t("work_finder.open_guide");
      guideBtn.setAttribute("aria-label", t("local.folder_action", { name: title.textContent, action: guideBtn.title }));
      guideBtn.setAttribute("aria-controls", "source-guide");
      guideBtn.setAttribute("aria-expanded", "false");
      guideBtn.appendChild(sourceInfoIcon());
      guideBtn.addEventListener("click", () => showSourceGuide(match.source, guideBtn));
      const heading = document.createElement("span");
      heading.className = "work-finder-item-heading";
      heading.append(title, guideBtn);
      text.append(heading, note);
      actions.appendChild(selectBtn);
      li.append(text, actions);
      list.appendChild(li);
    }
    onlineGroup.appendChild(list);
  } else {
    const none = document.createElement("p");
    none.className = "work-finder-item-note";
    none.textContent = t("work_finder.none_online");
    onlineGroup.appendChild(none);
  }
  built.push(onlineGroup);

  if (Array.isArray(work.releases) && work.releases.length) {
    const relGroup = document.createElement("div");
    relGroup.className = "work-finder-group";
    const relHeading = document.createElement("h5");
    relHeading.textContent = t("work_finder.releases_heading");
    const list = document.createElement("ul");
    list.className = "work-finder-items";
    for (const pk of work.releases) {
      const li = document.createElement("li");
      li.className = "work-finder-item";
      const text = document.createElement("span");
      text.className = "work-finder-item-text";
      const title = document.createElement("span");
      title.className = "work-finder-item-title";
      const dsKey = "release.ds." + pk;
      title.textContent = t(dsKey);
      text.appendChild(title);
      const actions = document.createElement("span");
      actions.className = "work-finder-item-actions";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "open";
      btn.textContent = t("work_finder.open_release");
      btn.setAttribute("aria-label", t("local.folder_action", { name: title.textContent, action: btn.textContent }));
      btn.addEventListener("click", () => { void openWorkFinderRelease(pk); });
      actions.appendChild(btn);
      li.append(text, actions);
      list.appendChild(li);
    }
    relGroup.append(relHeading, list);
    built.push(relGroup);
  }

  if (Array.isArray(work.external_imports) && work.external_imports.length) {
    const extGroup = document.createElement("div");
    extGroup.className = "work-finder-group";
    const extHeading = document.createElement("h5");
    extHeading.textContent = t("work_finder.external_heading");
    const list = document.createElement("ul");
    list.className = "work-finder-items";
    for (const code of work.external_imports) {
      const li = document.createElement("li");
      li.className = "work-finder-item";
      const text = document.createElement("span");
      text.className = "work-finder-item-text";
      const title = document.createElement("span");
      title.className = "work-finder-item-title";
      const extKey = "work_finder.external." + code;
      title.textContent = t(extKey);
      text.appendChild(title);
      if (code === "ctp") {
        const note = document.createElement("span");
        note.className = "work-finder-item-note";
        note.textContent = t("work_finder.ctp_address");
        text.appendChild(note);
      }
      const actions = document.createElement("span");
      actions.className = "work-finder-item-actions";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "open";
      btn.textContent = t("work_finder.open_import_view");
      btn.setAttribute("aria-label", t("local.folder_action", { name: title.textContent, action: btn.textContent }));
      btn.addEventListener("click", () => openWorkFinderExternal(code));
      actions.appendChild(btn);
      li.append(text, actions);
      list.appendChild(li);
    }
    extGroup.append(extHeading, list);
    built.push(extGroup);
  }

  groups.replaceChildren(...built);
  cardEl.classList.remove("is-hidden");
}
async function selectWorkFinderOnline(match) {
  const box = sourceBoxes.find(
    item => item.value === match.source || (match.source === "docusky" && item.value.startsWith("docusky:"))
  );
  if (!box) return;
  if (!box.checked && sources().length >= MAX_SOURCES) {
    const note = typeof document.getElementById === "function" ? document.getElementById("sources-selection-notice") : null;
    if (note) {
      const msg = t("sources.limit_reached");
      if (typeof setLiveStatusText === "function") setLiveStatusText(note, msg, { reannounce: true });
      else note.textContent = msg;
    }
    focusSource(allSourceBoxes().find(item => item.checked));
    return;
  }
  if (!box.checked && sources().length < MAX_SOURCES) {
    box.checked = true;
  }
  if (match.source === "historydb" && match.site && historydbSites.includes(match.site)) {
    historydbSite = match.site;
    historydbSiteSelect.value = match.site;
  } else if (match.source === "kyudb" && match.collection &&
      Array.from(kyudbSelect.options).some(option => option.value === match.collection)) {
    setKyudbCollection(match.collection);
  } else if (match.source === "ryuoki" && match.collection &&
      Array.from(ryuokiSelect.options).some(option => option.value === match.collection)) {
    setRyuokiCollection(match.collection);
  } else if (match.source === "docusky" && match.database && typeof docuskySelect !== "undefined") {
    const targetSource = match.database === "佛寺志靈應故事" ? "docusky" : `docusky:${match.database}`;
    if (![...docuskySelect.options].some(option => option.value === targetSource)) {
      docuskyOption(targetSource, match.database, true);
    }
    docuskySelect.value = targetSource;
    box.value = targetSource;
  }
  updateSource();
  updateSelectionNotice();
  if (match.source === "kyudb" && kyudbSelect.options.length) {
    // Archive-wide entries preserve the group. Focus it before a slow
    // preference write so readers can verify or change the choice.
    focusSource(kyudbSelect);
    return saveSources();
  }
  if (match.source === "sinoryukyu") {
    focusSource(excludeRekidai);
    return saveSources();
  }
  await saveSources();
  focusSource(box);
}
async function openWorkFinderRelease(pk) {
  try {
    if (!release.datasets.length) release.datasets = await api().datasets();
    const dataset = release.datasets.find(d => d.pk === pk);
    if (dataset) {
      release.institute = dataset.institute;
      release.pk = pk;
    }
  } catch {}
  showView("import");
  showImportProviders(true);
  document.getElementById("release-open")?.click();
}
function openWorkFinderExternal(code) {
  showView("import");
  showImportProviders(true);
  if (code === "ctp") {
    document.getElementById("ctp-open")?.click();
  } else if (code === "release_local") {
    const savedDetails = document.getElementById("release-file")?.closest?.("details");
    if (savedDetails) savedDetails.open = true;
    document.getElementById("release-open")?.click();
  } else {
    openExternal(code);
  }
}
async function loadWorkFinder() {
  try {
    const answer = await api().work_finder?.();
    if (Array.isArray(answer?.works)) {
      workFinderCatalog = answer.works;
      renderWorkFinder();
    }
  } catch {}
}
document.getElementById("work-finder-select")?.addEventListener("change", renderWorkFinderDetail);

function exportablePanels() {
  if (typeof lastAnswers === "undefined" || !Array.isArray(lastAnswers)) return [];
  const panels = [];
  for (const entry of lastAnswers) {
    const answer = entry?.answer;
    if (!answer || answer.error || answer.stopped) continue;
    if (typeof answer.snapshot_id === "string" && answer.snapshot_id) {
      const panelEntry = { source: entry.source, snapshot_id: answer.snapshot_id };
      if (typeof effectivePanelSort === "function") {
        panelEntry.sort = effectivePanelSort(
          entry.source,
          entry,
          typeof panelDateStats === "function" ? panelDateStats(answer) : null
        );
      }
      panels.push(panelEntry);
    } else if (entry.source === "itkc" && answer.session?.id) {
      const revision = answer.session.displayedRevision ?? answer.session.revision;
      if (Number.isInteger(revision) && revision >= 0) {
        const panelEntry = { source: "itkc", session_id: answer.session.id, revision };
        if (typeof effectivePanelSort === "function") {
          panelEntry.sort = effectivePanelSort(
            "itkc",
            entry,
            typeof panelDateStats === "function" ? panelDateStats(answer) : null
          );
        }
        panels.push(panelEntry);
      }
    }
  }
  return panels;
}

let exportBusy = false;
function syncResultsBar() {
  if (typeof reviewUI !== "undefined") reviewUI.sync();
  const bar = document.getElementById("results-bar");
  if (!bar) return;
  const hasPanels = Boolean(document.querySelector("#panels .panel"));
  const statusEl = document.getElementById("status");
  const hasStatus = Boolean(statusEl.textContent || statusEl.dataset?.livePending);
  bar.classList.toggle("is-hidden", !hasPanels && !hasStatus);
  const ready = exportablePanels();
  const busy = typeof searchBusy !== "undefined" ? Boolean(searchBusy) : false;
  const exportBtn = document.getElementById("export-results");
  if (exportBtn) {
    exportBtn.disabled = busy || exportBusy;
    exportBtn.title = !ready.length && !busy && !exportBusy ? t("error.export_empty") : "";
  }
  const exportFmt = document.getElementById("export-format");
  if (exportFmt) exportFmt.disabled = busy || exportBusy || !ready.length;
}
function syncSearchButton() {
  const button = document.querySelector("#search .go");
  if (!button) return;
  const focused = document.activeElement;
  const run = typeof activeRun === "undefined" ? null : activeRun;
  const active = Boolean(run && !run.finished);
  // An empty source selection is routed to the source view by the submit
  // handler; disabling the button here would make that feedback unreachable.
  const blocked = searchBusy || normBusy;
  button.disabled = blocked;
  const panelBlocked = blocked || Boolean(run?.normalizationChanged || run?.stopRequested);
  for (const selector of [
    ".source-retry", ".panel-sort-toggle.is-server-requery", ".continuation-advance",
    ".continuation-apply", ".continuation-retry",
  ]) {
    document.querySelectorAll("#panels " + selector).forEach(control => { control.disabled = panelBlocked; });
  }
  const stop = typeof document.getElementById === "function" ? document.getElementById("search-stop") : null;
  if (stop) {
    stop.classList.toggle("is-hidden", !active);
    stop.disabled = !active || Boolean(run.stopRequested);
  }
  const clear = typeof document.getElementById === "function" ? document.getElementById("results-clear") : null;
  if (clear) clear.disabled = Boolean(active && !run.stopRequested);
  form.setAttribute("aria-busy", String(blocked));
  globalThis.workspaceUI?.busy(searchBusy);
  globalThis.syncNormalizationButtons?.();
  syncResultsBar();
  if (typeof holdFocus === "function") holdFocus(focused);
}
function updateSelectionNotice() {
  const notice = document.getElementById("selection-notice");
  if (!notice) return;
  const submitted = lastAnswers.map(entry => entry.source);
  const selected = sources();
  const changed = submitted.length > 0 && (submitted.length !== selected.length
    || submitted.some((source, index) => source !== selected[index])
    || lastAnswers.some(({ source, request }) => source === "historydb"
      ? request?.site !== historydbSite
      : source === "nahf"
        ? request?.item !== nahfItem
        : source === "kyudb"
          ? (request?.collection ?? "GMS") !== kyudbCollection
          : source === "sinoryukyu"
            ? (request?.collection ?? "all") !== sinoryukyuCollection
            : source === "ryuoki"
              ? (request?.collection ?? "01") !== ryuokiCollection
              : source === "sinicacorp"
                ? (request?.collection ?? "akiwi") !== sinicacorpCollection
                : source === "ships" && request?.database !== shipsDatabase));
  const text = changed ? t("results.selection_changed") : "";
  if (typeof setLiveStatusText === "function") setLiveStatusText(notice, text);
  else notice.textContent = text;
}

// The next search's target, shown beside the fields. `#selection-notice` says
// instead that the panels on screen were submitted for a different selection;
// keeping them separate stops a changed selection from relabelling old results.
function updateSearchScope() {
  const label = document.getElementById("search-scope-label");
  const list = document.getElementById("search-scope-list");
  const count = document.getElementById("search-scope-count");
  const change = document.getElementById("search-scope-change");
  if (!label || !list || !count || !change) return;
  const chosen = sources();
  // One entry per selected ID/slot, in source order: two slots may open the same
  // folder and still be distinct search targets, and the count counts slots.
  label.textContent = t("search.scope.label");
  change.textContent = t("search.scope.change");
  count.textContent = chosen.length
    ? t("search.scope.count", { n: numberText(chosen.length), max: numberText(MAX_SOURCES) })
    : t("search.scope.empty");
  list.replaceChildren(...chosen.map(code => {
    const item = document.createElement("li");
    item.dataset.source = code;
    if (code === "kyudb") item.textContent = collectionTarget(code, kyudbCollection);
    else if (code === "sinoryukyu") item.textContent = collectionTarget(code, sinoryukyuCollection);
    else if (code === "ryuoki") item.textContent = collectionTarget(code, ryuokiCollection);
    else if (code === "sinicacorp") item.textContent = collectionTarget(code, sinicacorpCollection);
    else item.textContent = sourceName(code);
    return item;
  }));
  list.classList.toggle("is-hidden", chosen.length === 0);
  const warning = document.getElementById("search-transport-warning");
  if (warning) {
    const exposed = chosen.filter(code => HTTP_SOURCES.includes(code));
    warning.hidden = exposed.length === 0;
    warning.textContent = exposed.length ? t("search.http_warning", { sources: joinText(exposed.map(sourceName)) }) : "";
    // Pattern fields are left out: a pattern search never reaches these sources.
    for (const id of ["query", "first", "second"]) {
      const field = document.getElementById(id);
      if (!field) continue;
      const descriptions = new Set((field.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean));
      if (warning.hidden) descriptions.delete(warning.id);
      else descriptions.add(warning.id);
      field.setAttribute("aria-describedby", [...descriptions].join(" "));
    }
  }
}

// Older searches without a stored choice used the original provider default.
function collectionTarget(code, collection) {
  const fallback = code === "kyudb" ? "GMS"
    : code === "ryuoki" ? "01"
      : code === "sinicacorp" ? "akiwi"
        : "all";
  const key = `source.${code}.collection.${collection || fallback}`;
  const label = t(key);
  const name = sourceName(code);
  return label === key ? name : joinText([name, label]);
}

// Only a submit with no usable source shows this reason; ordinary navigation to
// the Sources view must not report a search error the researcher did not make.
let sourceChoiceReasonVisible = false;
function showSourceChoiceReason() {
  const note = document.getElementById("sources-selection-notice");
  if (!note) return;
  sourceChoiceReasonVisible = true;
  const text = t("sources.selection_required");
  if (typeof setLiveStatusText === "function") setLiveStatusText(note, text, { reannounce: true });
  else note.textContent = text;
}
function clearSourceChoiceReason() {
  const note = document.getElementById("sources-selection-notice");
  if (!note) return;
  sourceChoiceReasonVisible = false;
  if (typeof setLiveStatusText === "function") setLiveStatusText(note, "");
  else note.textContent = "";
}
function syncSourceChoiceReason() {
  const note = document.getElementById("sources-selection-notice");
  if (!note) return;
  if (!sourceChoiceReasonVisible) {
    // The boxes left over become disabled at the limit; say why.
    const limit = sources().length >= MAX_SOURCES ? t("sources.limit_reached") : "";
    if (typeof setLiveStatusText === "function") setLiveStatusText(note, limit);
    else note.textContent = limit;
    return;
  }
  // A visible reason follows the catalog and disappears as soon as the
  // selection can run, so it never lingers over a usable target.
  if (hasUsableSources()) { clearSourceChoiceReason(); return; }
  const text = t("sources.selection_required");
  // Repeating the same sentence on every source edit would re-announce it.
  if (typeof setLiveStatusText === "function") setLiveStatusText(note, text);
  else if (note.textContent !== text) note.textContent = text;
}

function clearResults() {
  clearSearchValidation();
  if (typeof reviewUI !== "undefined") reviewUI.clear();
  const run = typeof activeRun === "undefined" ? null : activeRun;
  if (run && !run.finished) {
    // Clearing while calls are in flight is a stop request, not an unlock: the
    // held requests must finish before another search can start.
    run.cleared = true;
    if (!run.stopRequested) void requestSearchStop({ fromClear: true });
    else setStatusKey(run.stopAck === "failed" ? "results.stop_unconfirmed" : "results.stopping");
    lastAnswers = [];
    document.getElementById("panels").replaceChildren();
    if (typeof setExportStatus === "function") setExportStatus("", null);
    updateWelcome();
    updateSelectionNotice();
    syncSearchButton();
    return;
  }
  searchVersion++;
  terminalStatusKey = "";
  activeRun = null;
  api().invalidate_searches?.(searchVersion)?.catch(() => {});
  api().clear_result_snapshots?.()?.catch(() => {});
  lastAnswers = [];
  document.getElementById("status").textContent = "";
  document.getElementById("panels").replaceChildren();
  if (typeof setExportStatus === "function") setExportStatus("", null);
  updateWelcome();
  updateSelectionNotice();
  syncSearchButton();
}
document.getElementById("results-clear").addEventListener("click", clearResults);
document.getElementById("search-scope-change").addEventListener("click", () => showView("sources"));
const searchStopButton = document.getElementById("search-stop");
if (searchStopButton) searchStopButton.addEventListener("click", () => { void requestSearchStop(); });
function updateHint() {
  const current = mode();
  form.classList.toggle("is-compound", current === "pair");
  form.classList.toggle("is-pattern", current === "pattern");
  const hintKey = current === "pair"
    ? "search.hint.compound"
    : current === "pattern"
      ? "search.hint.pattern"
      : "search.hint.single";
  document.getElementById("search-help").textContent = t(hintKey);
  if (sourceGuideCode && modeHelpEntry(sourceGuideCode)) {
    sourceGuideCode = modeHelpKey();
    refreshSourceGuide();
    placeSourceGuide();
  }
}

// Marks from the server (spec 11): 【strong】, 〖weak〗, and a backslash before a source
// character that would otherwise read as a mark. Built as DOM nodes, never as HTML.
function marked(text) {
  const out = document.createDocumentFragment();
  let buffer = "";
  let open = null;
  const flush = () => {
    if (!buffer) return;
    if (open) {
      const el = document.createElement(open === "【" ? "mark" : "span");
      el.className = open === "【" ? "term" : "weak";
      el.textContent = buffer;
      out.appendChild(el);
    } else {
      out.appendChild(document.createTextNode(buffer));
    }
    buffer = "";
  };
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (c === "\\" && i + 1 < text.length) { buffer += text[++i]; continue; }
    if (c === "【" || c === "〖") { flush(); open = c; continue; }
    if (c === "】" || c === "〗") { flush(); open = null; continue; }
    buffer += c;
  }
  flush();
  return out;
}

// The `…` a local row carries at a truncated text start or end (spec 11) marks
// an edge not verified as the work's edge, not cut text, so the window drops
// it; the row's `edges` flags say which strings carry one, because a source
// text can hold `…` itself. Whole sentences left out of the shown context are
// labelled instead. Rows without `edges` (online references) are kept as sent.
function displayParts(row) {
  const edges = row && typeof row.edges === "object" && row.edges ? row.edges : {};
  const trimStart = (text, on) => (on && text.startsWith("…") ? text.slice(1) : text);
  const trimEnd = (text, on) => (on && text.endsWith("…") ? text.slice(0, -1) : text);
  const segment = trimStart(String(row?.segment || ""), edges.segment_start_mark === true);
  return {
    before: trimStart(String(row?.before || ""), edges.context_start_mark === true),
    segment: trimEnd(segment, edges.segment_end_mark === true),
    after: trimEnd(String(row?.after || ""), edges.context_end_mark === true),
    omittedBefore: edges.omitted_before === true,
    omittedAfter: edges.omitted_after === true,
  };
}

// A UI label inside source text: not Literary Sinitic, and left out of a copy.
function omissionLabel(key) {
  const label = document.createElement("span");
  label.className = "omitted";
  label.lang = document.documentElement.lang || "";
  label.textContent = t(key);
  return label;
}

// A long passage opens at its hits: only text far from every hit is folded, so
// each marked occurrence stays on screen. Without a mark the opening is shown.
const FOLD_OVER = 240;
const FOLD_CONTEXT = 60;
const FOLD_MIN = 40;
const FOLD_OPENING = 180;
const JOINS_PREVIOUS = /^[\uDC00-\uDFFF\uFE00-\uFE0F\p{M}]/u;
// Whole characters only: a cut must not separate a surrogate pair or a
// variation selector from the character before it.
function foldBoundary(text, index) {
  let at = Math.max(0, Math.min(index, text.length));
  while (at > 0 && at < text.length && (JOINS_PREVIOUS.test(text[at])
    || (text[at] === "\uDB40" && /[\uDD00-\uDDEF]/.test(text[at + 1] || "")))) at++;
  return at;
}
function foldRanges(text, hits) {
  if (text.length <= FOLD_OVER) return [];
  const shown = hits.length
    ? hits.map(([start, end]) => [start - FOLD_CONTEXT, end + FOLD_CONTEXT])
    : [[0, FOLD_OPENING]];
  const folds = [];
  let at = 0;
  for (const [start, end] of [...shown.sort((a, b) => a[0] - b[0]), [text.length, text.length]]) {
    const from = foldBoundary(text, at);
    const to = foldBoundary(text, start);
    if (to - from >= FOLD_MIN) folds.push([from, to]);
    at = Math.max(at, end);
  }
  return folds;
}

// Folds the source text held in `parts` (elements filled by marked()) and puts
// the control after `line`. The text stays in the document and only the
// `is-folded` class on `host` changes, so KWIC can move the nodes meanwhile.
// The fold label is selectable: a copy across a fold must not read as
// continuous source text.
function foldExcerpt(host, line, parts, item) {
  if (line.hidden) return;
  const runs = [];
  const hits = [];
  let text = "";
  for (const part of parts) {
    for (const node of part.childNodes) {
      if (node.nodeType !== 3 && node.matches(".omitted")) continue;
      const start = text.length;
      text += node.textContent;
      if (node.nodeType === 3) runs.push({ node, part, start, end: text.length });
      else hits.push([start, text.length]);
    }
  }
  const folds = foldRanges(text, hits);
  if (!folds.length) return;
  const pieces = new Map(folds.map(fold => [fold, []]));
  for (const { node, part, start, end } of runs) {
    const cut = [];
    let at = start;
    for (const fold of folds) {
      const from = Math.max(fold[0], start);
      const to = Math.min(fold[1], end);
      if (from >= to) continue;
      if (from > at) cut.push(text.slice(at, from));
      const piece = document.createElement("span");
      piece.className = "fold-text";
      piece.textContent = text.slice(from, to);
      pieces.get(fold).push({ piece, part });
      cut.push(piece);
      at = to;
    }
    if (!cut.length) continue;
    if (at < end) cut.push(text.slice(at, end));
    node.replaceWith(...cut);
  }
  for (const found of pieces.values()) {
    // One label per fold, in the matched passage when the fold reaches it: the
    // reader can hide the surrounding context.
    const { piece } = found.find(({ part }) => !part.matches(".ctx")) || found[0];
    const label = document.createElement("span");
    label.className = "fold-mark";
    label.lang = document.documentElement.lang || "";
    label.textContent = t("results.folded");
    piece.before(label);
  }
  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "link-button fold-toggle";
  const count = Array.from(text).length;
  const show = open => {
    host.classList.toggle("is-folded", !open);
    toggle.setAttribute("aria-expanded", String(open));
    toggle.textContent = open ? t("results.fold") : t("results.unfold", { n: numberText(count) }, count);
    toggle.setAttribute("aria-label", item
      ? t("review.item_action", { item, action: toggle.textContent }) : toggle.textContent);
  };
  toggle.addEventListener("click", event => {
    const open = host.classList.contains("is-folded");
    // Opening adds text above the hit and closing removes it above the button;
    // the place the reader is looking at must not move.
    const anchor = open ? line.querySelector("mark.term") || line : toggle;
    const scroller = host.closest(".dialog-scroll")
      || (matchMedia("(min-width: 720px)").matches ? document.getElementById("main") : document.scrollingElement);
    const top = anchor.getBoundingClientRect().top;
    show(open);
    scroller.scrollTop += anchor.getBoundingClientRect().top - top;
    // The button is now below the whole text. From the keyboard, reading starts
    // at the text; the next Tab reaches the button again.
    if (open && event.detail === 0) {
      line.tabIndex = -1;
      line.focus({ preventScroll: true });
    }
  });
  show(false);
  line.after(toggle);
}

const CITATION_FIELDS = Object.freeze([
  ["item_id", "source.vietdien.citation_item"],
  ["title_han", "source.vietdien.citation_title"],
  ["page", "source.vietdien.citation_page"],
  ["number", "source.sat.citation_no"],
  ["pages", "source.sat.citation_pages"],
  ["hits", "source.sat.citation_hits"],
  ["uci", "source.aksarchive.citation_uci"],
  ["date", "source.aksarchive.citation_date"],
  ["report", "source.nrich.citation_report"],
  ["institution", "source.nrich.citation_institution"],
  ["rights", "source.nrich.citation_rights"],
  ["thdl_reference", "source.thdl.citation_reference"],
  ["thdl_file", "source.thdl.citation_file"],
  ["cand_collection", "source.cand.citation_collection"],
  ["kyudb_collection", "source.kyudb.citation_collection"],
  ["kyudb_item_cd", "source.kyudb.citation_item_cd"],
  ["kyudb_call_number", "source.kyudb.citation_call_number"],
  ["kyudb_editor", "source.kyudb.citation_editor"],
  ["kyudb_number", "source.kyudb.citation_number"],
  ["kyudb_parties", "source.kyudb.citation_parties"],
  ["kyudb_volume", "source.kyudb.citation_volume"],
  ["kyudb_date", "source.kyudb.citation_date"],
  ["kyudb_type", "source.kyudb.citation_type"],
  ["kyudb_classification", "source.kyudb.citation_classification"],
  ["uigwe_book", "source.uigwe.citation_book"],
  ["uigwe_section", "source.uigwe.citation_section"],
  ["uigwe_date", "source.uigwe.citation_date"],
  ["csid_dynasty", "source.csid.citation_dynasty"],
  ["csid_date", "source.csid.citation_date"],
  ["csid_kind", "source.csid.citation_kind"],
  ["csid_number", "source.csid.citation_number"],
  ["woodslip_reg_id", "source.woodslip.citation_reg_id"],
  ["woodslip_slip_number", "source.woodslip.citation_slip_number"],
  ["woodslip_site", "source.woodslip.citation_site"],
  ["woodslip_era", "source.woodslip.citation_era"],
  ["woodslip_form", "source.woodslip.citation_form"],
  ["woodslip_material", "source.woodslip.citation_material"],
  ["woodslip_dimensions", "source.woodslip.citation_dimensions"],
  ["mokkanko_source", "source.mokkanko.citation_source"],
  ["mokkanko_site", "source.mokkanko.citation_site"],
  ["mokkanko_type", "source.mokkanko.citation_type"],
  ["mokkanko_dimensions", "source.mokkanko.citation_dimensions"],
  ["ryuoki_archive_id", "source.ryuoki.citation_archive_id"],
  ["ryuoki_series", "source.ryuoki.citation_series"],
  ["ryuoki_volume", "source.ryuoki.citation_volume"],
  ["ryuoki_number", "source.ryuoki.citation_number"],
  ["ryuoki_calendar", "source.ryuoki.citation_calendar"],
  ["ryuoki_sender", "source.ryuoki.citation_sender"],
  ["ryuoki_recipient", "source.ryuoki.citation_recipient"],
  ["ryuoki_form", "source.ryuoki.citation_form"],
  ["ryuoki_editor", "source.ryuoki.citation_editor"],
  ["ryuoki_provider", "source.ryuoki.citation_provider"],
  ["diary_id", "source.diary.citation_id"],
  ["diary_section", "source.diary.citation_section"],
  ["waks_id", "source.waks.citation_id"],
  ["waks_project", "source.waks.citation_project"],
  ["waks_institution", "source.waks.citation_institution"],
  ["waks_book", "source.waks.citation_book"],
  ["waks_author", "source.waks.citation_author"],
  ["waks_contact", "source.waks.citation_contact"],
  ["waks_provider", "source.waks.citation_provider"],
  ["regional_id", "source.regional.citation_id"],
  ["regional_institution", "source.regional.citation_institution"],
  ["regional_type", "source.regional.citation_type"],
  ["regional_category", "source.regional.citation_category"],
  ["regional_author", "source.regional.citation_author"],
  ["jozen_line", "source.jozen.citation_line"],
  ["jozen_author_volume", "source.jozen.citation_author_volume"],
  ["jurin_key", "source.jurin.citation_key"],
  ["jurin_author", "source.jurin.citation_author"],
  ["jurin_date", "source.jurin.citation_date"],
  ["jurin_location", "source.jurin.citation_location"],
  ["shinshu_edition", "source.shinshu.citation_edition"],
  ["shinshu_location", "source.shinshu.citation_location"],
  ["sinoryukyu_id", "source.sinoryukyu.citation_id"],
  ["sinoryukyu_source", "source.sinoryukyu.citation_source"],
  ["sinoryukyu_date", "source.sinoryukyu.citation_date"],
  ["sinicacorp_collection", "source.sinicacorp.citation_collection"],
  ["sinicacorp_work", "source.sinicacorp.citation_work"],
  ["sinicacorp_chapter", "source.sinicacorp.citation_chapter"],
  ["sinicacorp_passage", "source.sinicacorp.citation_passage"],
  ["sinicacorp_provider", "source.sinicacorp.citation_provider"],
  ["huidian_id", "source.huidian.citation_id"],
  ["huidian_heading", "source.huidian.citation_heading"],
  ["huidian_date", "source.huidian.citation_date"],
  ["nrich_epigraphy_period", "source.nrich_epigraphy.citation_period"],
  ["nrich_epigraphy_transcription", "source.nrich_epigraphy.citation_transcription"],
  ["nrich_epigraphy_interpretation", "source.nrich_epigraphy.citation_interpretation"],
]);

function card(row, number, section) {
  const node = document.getElementById("card").content.firstElementChild.cloneNode(true);
  if (typeof row.id === "string" && (
    row.id.startsWith("csid:") || row.id.startsWith("cand:") || row.id.startsWith("ryuoki:") ||
    row.id.startsWith("jozen:") ||
    row.id.startsWith("jurin:") ||
    row.id.startsWith("shinshu:") ||
    row.id.startsWith("nrich_epigraphy:") ||
    (!row.segment && /^(?:sinoryukyu|huidian|kyudb|woodslip|fosizhi|uigwe|diary|regional|waks):/.test(row.id))
  )) {
    node.querySelector(".text").hidden = true;
  }
  // After the hidden check above: a passage the card may not show is not
  // offered to the character comparison either.
  if (typeof reviewUI !== "undefined") reviewUI.card(node, row, section, number);
  if (typeof row.id === "string" && /^(?:nrich|sinoryukyu|huidian|diary|regional|vietdien|kyudb|woodslip|mokkanko|fosizhi|uigwe|waks):/.test(row.id)) {
    // Mixed Hanja/Idu (NRICH), Hán/Nôm OCR (Việt Điển) or Korean/Han manuscripts
    // (AKS archive, Kyujanggak): no determined language. Keep the supplied text
    // without assigning a reading language from its characters.
    for (const part of [".text", ".before", ".seg", ".after"]) {
      const span = node.querySelector(part);
      if (span) span.setAttribute("lang", "und");
    }
  }
  // The position in its group, so a result can be found again by number.
  node.dataset.number = String(number);
  node.querySelector(".num").textContent = String(number);
  const src = node.querySelector(".src");
  src.textContent = row.title;
  if (/^https?:\/\//.test(row.link || "")) {
    // Opens the source's own page in the system browser, not inside the window.
    src.href = row.link;
    src.dataset.link = row.link;
    src.addEventListener("click", event => { event.preventDefault(); openSourceLink(row.link); });
  } else {
    src.removeAttribute("href");
  }
  node.querySelector(".era").textContent = eraText(row.era);
  const patternBadge = node.querySelector(".pattern-id");
  if (patternBadge) {
    // One expression typed in the window has only an internal ID.
    if (row.pattern_id && row.pattern_id !== "gui-pattern") {
      patternBadge.textContent = t("results.pattern_id_label", { id: row.pattern_id });
      patternBadge.classList.remove("is-hidden");
    } else {
      patternBadge.textContent = "";
      patternBadge.classList.add("is-hidden");
    }
  }
  if (row.matched_field) {
    node.dataset.matchedField = row.matched_field;
  }
  const reasons = node.querySelector(".reasons");
  // A break is a fact about the source text, not a reason for the row's group.
  const crossesBreak = row.edges && row.edges.crosses_break === true;
  [...row.reasons, ...(crossesBreak ? ["crosses_break"] : [])].forEach(code => {
    const span = document.createElement("span");
    span.className = "reason";
    span.textContent = t(`reason.${code}`);
    reasons.appendChild(span);
  });
  const parts = displayParts(row);
  const before = node.querySelector(".before");
  if (parts.omittedBefore) before.appendChild(omissionLabel("results.omitted_before"));
  before.appendChild(marked(parts.before));
  node.querySelector(".seg").appendChild(marked(parts.segment));
  const after = node.querySelector(".after");
  after.appendChild(marked(parts.after));
  if (parts.omittedAfter) after.appendChild(omissionLabel("results.omitted_after"));
  if (typeof foldExcerpt === "function" && parts.before.length + parts.segment.length + parts.after.length > FOLD_OVER) {
    foldExcerpt(node, node.querySelector(".text"), [before, node.querySelector(".seg"), after],
      joinText([String(number), row.title || ""].filter(Boolean)));
  }
  const citation = node.querySelector(".citation");
  if (citation && row.citation) {
    const parts = [];
    for (const [field, label] of CITATION_FIELDS) {
      if (row.citation[field]) parts.push(t(label, { value: row.citation[field] }));
    }
    if (parts.length) {
      citation.textContent = joinText(parts);
      citation.classList.remove("is-hidden");
    }
  }
  const footer = node.querySelector("footer");
  if (row.kind === "occurrence") {
    footer.classList.add("is-hidden");
  } else if (Array.isArray(row.slots) && row.slots.length) {
    const slotElements = row.slots.map(entry => {
      const slot = document.createElement("span");
      const slotClass = entry.name === "A" ? " a" : entry.name === "B" ? " b" : "";
      slot.className = `slot${slotClass}`;
      const label = document.createElement("span");
      label.className = "slot-label";
      label.textContent = t("slot.named.label", { slot: entry.name });
      const v = document.createElement("span");
      v.className = "v";
      v.lang = "lzh";
      if (entry.value) v.textContent = entry.value;
      else { v.textContent = t("slot.none"); v.classList.add("none"); }
      slot.append(label, v);
      return slot;
    });
    footer.replaceChildren(...slotElements);
  } else {
    const a = node.querySelector(".a .v");
    if (row.a) a.textContent = row.a;
    else { a.textContent = t("slot.none"); a.classList.add("none"); }
    const b = node.querySelector(".b .v");
    if (row.b.length) b.textContent = row.b.join(" · ");
    else { b.textContent = t("slot.none"); b.classList.add("none"); }
    for (const [slotName, labelKey] of [["a", "slot.a.label"], ["b", "slot.b.label"]]) {
      const label = node.querySelector(`.slot.${slotName} .slot-label`);
      if (!label) continue;
      label.textContent = t(labelKey);
    }
  }
  const ctxPanel = section?.closest?.(".panel");
  const ctxSource = ctxPanel?.dataset?.source || "";
  const ctxAnswer = ctxPanel && typeof panelAnswers !== "undefined" ? panelAnswers.get(ctxPanel) : null;
  if (
    typeof LOCAL_SOURCES !== "undefined"
    && LOCAL_SOURCES.includes(ctxSource)
    && ctxAnswer?.snapshot_id
    && row?.id
  ) {
    const ctxBtn = document.createElement("button");
    ctxBtn.type = "button";
    ctxBtn.className = "link-button card-context-open";
    const ctxLabel = t("context.open");
    ctxBtn.textContent = ctxLabel;
    const itemLabel = joinText([number === undefined ? "" : String(number), row.title || ""].filter(Boolean));
    ctxBtn.setAttribute("aria-label", itemLabel ? t("review.item_action", { item: itemLabel, action: ctxLabel }) : ctxLabel);
    ctxBtn.addEventListener("click", () => {
      if (typeof openLocalContext === "function") {
        void openLocalContext({ source_id: ctxSource, snapshot_id: ctxAnswer.snapshot_id, row_id: row.id });
      }
    });
    node.querySelector(".card-actions")?.append(ctxBtn);
  }
  globalThis.workspaceUI?.prepareCard(node);
  return node;
}

function pageStartFor(number) {
  return resultState.pageStartFor(number, PAGE);
}

// A new fill replaces the pending page; opening must never use an older locale,
// sort or answer snapshot. Weak keys let removed result panels be collected.
const resultPages = new WeakMap();
function renderGroupPage(section) {
  if (section.isConnected === false || section.classList.contains("is-closed")
    || section.classList.contains("is-hidden")) return;
  resultPages.get(section)?.render();
}
function setGroupExpanded(section, expanded) {
  section.classList.toggle("is-closed", !expanded);
  section.querySelector(".group-toggle").setAttribute("aria-expanded", String(expanded));
  if (expanded) renderGroupPage(section);
}

// Enter a card's reading order without adding every card to the Tab sequence.
function focusResultCard(card, options) {
  if (card === document.activeElement) return;
  card.tabIndex = -1;
  card.addEventListener("blur", () => card.removeAttribute("tabindex"), { once: true });
  card.focus(options);
}

function showJumpTarget(section, page, list, number, origin) {
  const target = list.querySelector(`.card[data-number="${number}"]`);
  const current = () => resultPages.get(section) === page && !page.dirty
    && section.isConnected !== false && target.isConnected !== false
    && !section.classList.contains("is-closed") && !section.classList.contains("is-hidden");
  if (!target || !current() || document.activeElement !== origin
    || section.querySelector(".jump-to").value !== String(number)) return;
  focusResultCard(target, { preventScroll: true });
  // Fonts and new cards can change the offset after a jump. A later Tab or a
  // replacement page must cancel any alignment still waiting for layout.
  const align = () => {
    if (document.activeElement === target && current()) target.scrollIntoView({ block: "start" });
  };
  align();
  requestAnimationFrame(() => requestAnimationFrame(align));
  document.fonts?.ready?.then(align);
}

// Every result panel repeats these group controls with the same visible
// labels, so each one's accessible name also names its owner (the panel's
// source) and its group; otherwise a screen reader's control list offers a
// column of identical "Next page" entries. translate() resets the
// data-i18n-aria names to the bare label on a language change and renderAll()
// then refills every group, so this runs on every fill, not once per panel.
// Without an owner the bare catalog label stays.
// The group toggle's visible text already names the group (its label and
// count), so its name puts only the owner before that text. The text is read
// back from the toggle after the label and count are written, so the name
// keeps the template's spacing; writing the count after this call would leave
// the previous count in the name.
const GROUP_CONTROL_LABELS = Object.freeze([
  [".jump-to", "jump.label"],
  [".jump-go", "jump.go"],
  [".result-pages", "results.page_navigation"],
  [".page-previous", "results.previous_page"],
  [".page-next", "results.next_page"],
  [".page-retry", "itkc.page_retry"],
]);
function labelGroup(section, labelKey, owner, count) {
  const label = t(labelKey);
  section.querySelector(".label").textContent = label;
  section.querySelector(".n").textContent = t("results.count", { n: numberText(count) });
  const toggle = section.querySelector(".group-toggle");
  if (toggle) {
    const text = toggle.textContent;
    toggle.setAttribute("aria-label", owner ? t("review.item_action", { item: owner, action: text }) : text);
  }
  const item = owner ? joinText([owner, label]) : "";
  for (const [selector, key] of GROUP_CONTROL_LABELS) {
    const control = section.querySelector(selector);
    if (control) control.setAttribute("aria-label", item ? t("review.item_action", { item, action: t(key) }) : t(key));
  }
}

function setPageError(pageErrorEl, message, onRetry = null) {
  if (!pageErrorEl) return;
  const msgEl = pageErrorEl.querySelector?.(".page-error-message");
  const retryBtn = pageErrorEl.querySelector?.(".page-retry");
  const text = message || "";
  if (text) {
    pageErrorEl.classList.remove("is-inactive");
    if (retryBtn) {
      retryBtn.onclick = onRetry;
      retryBtn.classList.remove("is-hidden");
    }
    if (msgEl) {
      if (typeof setLiveStatusText === "function") setLiveStatusText(msgEl, text, { reannounce: true });
      else msgEl.textContent = text;
    }
  } else {
    pageErrorEl.classList.add("is-inactive");
    if (retryBtn) {
      retryBtn.onclick = null;
      retryBtn.classList.add("is-hidden");
    }
    if (msgEl) {
      if (typeof setLiveStatusText === "function") setLiveStatusText(msgEl, "");
      else msgEl.textContent = "";
    }
  }
}

function syncPageControls(section, navigation, bounds) {
  if (!navigation) return;
  const { start, shown, total, hideNav, prevDisabled, nextDisabled } = bounds;
  const prev = navigation.querySelector(".page-previous");
  const next = navigation.querySelector(".page-next");
  const fallback = section.querySelector(".jump-to") || section;
  if (typeof handoffDisabledControlFocus === "function") {
    handoffDisabledControlFocus(prev, hideNav || prevDisabled, !hideNav && !nextDisabled ? next : null, fallback);
    handoffDisabledControlFocus(next, hideNav || nextDisabled, !hideNav && !prevDisabled ? prev : null, fallback);
  }
  navigation.hidden = hideNav;
  if (prev) prev.disabled = prevDisabled;
  if (next) next.disabled = nextDisabled;
  const range = navigation.querySelector(".page-range");
  if (range) {
    range.textContent = t("results.page_range", {
      from: numberText(start + 1),
      to: numberText(shown),
      total: numberText(total),
    });
  }
}

function fill(section, rows, labelKey, keepVisibleWhenEmpty = false, keepHidden = false, owner = "") {
  section._sessionLoadToken = null;
  section.setAttribute?.("aria-busy", "false");
  setPageError(section.querySelector(".page-error"), "");
  const loadingEl = section.querySelector(".page-loading");
  if (loadingEl) {
    if (typeof setLiveStatusText === "function") setLiveStatusText(loadingEl, "");
    else loadingEl.textContent = "";
  }
  const list = section.querySelector(".list");
  const navigation = section.querySelector(".result-pages");
  if (navigation) {
    navigation.hidden = true;
    navigation.querySelector(".page-previous").onclick = null;
    navigation.querySelector(".page-next").onclick = null;
    navigation.querySelector(".page-range").textContent = "";
  }
  list.replaceChildren();
  labelGroup(section, labelKey, owner, rows.length);
  section.classList.toggle("is-hidden", keepHidden || (!keepVisibleWhenEmpty && rows.length === 0 && section.classList.contains("less")));
  if (!rows.length) {
    resultPages.delete(section);
    section.querySelector(".jump").hidden = true;
    section.querySelector(".jump-to").onkeydown = null;
    const jumpButton = section.querySelector(".jump-go");
    if (jumpButton) jumpButton.onclick = null;
    section.dataset.start = "0";
    section.dataset.shown = String(PAGE);
    const empty = document.createElement("p");
    empty.className = "card none";
    empty.textContent = t("results.none");
    list.appendChild(empty);
    return;
  }
  const page = { dirty: true, render: () => { if (page.dirty) showPage(start); } };
  resultPages.set(section, page);
  let start = 0, shown = 0;
  const showPage = (targetStart, move = false) => {
    const bounds = resultState.pageRange(targetStart, rows.length, PAGE);
    start = bounds.start;
    shown = bounds.shown;
    list.replaceChildren();
    page.dirty = true;
    if (section.isConnected !== false && !section.classList.contains("is-closed")
      && !section.classList.contains("is-hidden")) {
      list.replaceChildren(...rows.slice(start, shown).map((row, i) => card(row, start + i + 1, section)));
      page.dirty = false;
    }
    section.dataset.start = String(start);
    section.dataset.shown = String(shown);
    syncPageControls(section, navigation, bounds);
    if (move && !page.dirty) section.scrollIntoView?.({ block: "start" });
  };
  if (navigation) {
    navigation.querySelector(".page-previous").onclick = () => {
      if (start > 0) showPage(Math.max(0, start - PAGE), true);
    };
    navigation.querySelector(".page-next").onclick = () => {
      if (shown < rows.length) showPage(shown, true);
    };
  }
  showPage(section.dataset.start);
  setupJump(section, rows.length, (number, origin) => {
    const targetStart = pageStartFor(number);
    // Build only the requested page, even for a distant jump.
    if (page.dirty || targetStart < start || targetStart >= shown) {
      showPage(targetStart);
    }
    showJumpTarget(section, page, list, number, origin);
  });
}

// The number box at the top right of a group: pick a suggested number or type one,
// and the list scrolls so that result is at the top.
function setupJump(section, total, go) {
  const box = section.querySelector(".jump-to");
  const label = section.querySelector(".jump > label");
  const options = section.querySelector(".jump datalist");
  if (!section.id) section.id = `group-${Math.random().toString(36).slice(2)}`;
  box.id = `${section.id}-jump`;
  if (label) label.htmlFor = box.id;
  options.id = `${section.id}-jumps`;
  box.setAttribute("list", options.id);
  box.max = String(total);
  box.value = "";
  let step = total > 500 ? 100 : 50;
  if (total > 5000) {
    let base = 100;
    outer: while (true) {
      for (const mult of [1, 2, 5]) {
        step = base * mult;
        if (Math.ceil(total / step) <= 100) break outer;
      }
      base *= 10;
    }
  }
  options.replaceChildren(...Array.from({ length: Math.ceil(total / step) }, (_, i) => {
    const option = document.createElement("option");
    option.value = String(i * step + 1);
    return option;
  }));
  // A short list is quicker to read than to jump through.
  section.querySelector(".jump").hidden = total <= 10;
  const jump = () => {
    const number = resultState.jumpNumber(box.value, total);
    if (number === null) return;
    box.value = String(number);
    // A closed group hides its list, so scrolling it would move an invisible node
    // and the requested result would never appear. Open the group before `go`.
    section.classList.remove("is-closed");
    section.querySelector(".group-toggle").setAttribute("aria-expanded", "true");
    go(number, document.activeElement);
  };
  const button = section.querySelector(".jump-go");
  if (button) {
    button.textContent = t("jump.go");
    button.onclick = jump;
  }
  // No change or blur handler: picking a suggestion, editing, or leaving the box
  // must not move the list. Only the Go button or Enter jumps explicitly.
  box.onkeydown = event => {
    if (event.key !== "Enter" || event.isComposing || event.keyCode === 229 || event.repeat || event.defaultPrevented) return;
    event.preventDefault();
    jump();
  };
  // Typing in the box must not fold the group.
  box.onclick = event => event.stopPropagation();
}

// A year as text; years before the common era are negative in the data.
function yearText(value) {
  if (value === null || value === undefined) return "";
  return value < 0 ? t("era.bce", { n: -value }) : String(value);
}
// When a result dates from, as its source records it (cpe.gui.service rows: era).
// An online row may carry its provider's era name instead of a date
// (cpe.gui.online historydb rows: era is the subsite code).
function eraText(era) {
  if (!era) return "";
  if (typeof era === "string") return t(`source.historydb.site.${era}`);
  const year = value => yearText(value) || "?";
  if (era.kind === "author_life") return t("era.author_life", { from: year(era.from), to: year(era.to) });
  if (era.kind === "published") {
    const sourceText = String(era.text ?? "").trim();
    // Some sources repeat the numeric year as their date label. Suppress only
    // that exact duplicate; a source era name or qualified date stays intact.
    const text = sourceText === String(era.year) ? "" : sourceText;
    return t("era.published", { year: era.year, text }).trim();
  }
  if (era.kind === "dynasty") return t("era.dynasty", { dynasty: era.dynasty, from: year(era.from), to: year(era.to) }).trim();
  if (era.kind === "source_date") return String(era.label || "");
  if (era.kind === "manifest") {
    // The researcher's own label and years, shown as written: no catalog words.
    // Only the range punctuation between two years comes from the catalog.
    const years = era.to != null && era.to !== era.from
      ? t("era.manifest_range", { from: year(era.from), to: yearText(era.to) })
      : yearText(era.from);
    return [era.label, years].filter(Boolean).join(" ");
  }
  return "";
}
function sorted(rows) {
  return resultState.sorted(rows, document.getElementById("sort").value);
}
let sortSaveVersion = 0;
let sortSaveQueue = Promise.resolve();
let sortSaveError = false;
function updateSortStatus() {
  const status = document.getElementById("sort-status");
  if (!status) return;
  const text = sortSaveError ? t("sort.not_saved") : "";
  if (typeof setLiveStatusText === "function") {
    setLiveStatusText(status, text, { reannounce: Boolean(text) });
  } else {
    status.textContent = text;
  }
}
async function restoreSort() {
  const version = sortSaveVersion;
  try {
    const order = await api().saved_sort();
    if (version !== sortSaveVersion || !["source", "era", "era-desc"].includes(order)) return;
    document.getElementById("sort").value = order;
    renderAll();
  } catch {
    // An unavailable optional preference must not prevent startup or searching.
  }
}
function saveSort() {
  const order = document.getElementById("sort").value;
  const version = ++sortSaveVersion;
  sortSaveError = false;
  updateSortStatus();
  // Serialize writes so an earlier selection cannot win after a later one.
  // Queued selections that are already obsolete need not be written.
  sortSaveQueue = sortSaveQueue.then(async () => {
    if (version !== sortSaveVersion) return;
    let saved = false;
    try { saved = await api().save_sort(order); } catch {}
    if (version !== sortSaveVersion) return;
    sortSaveError = !saved;
    updateSortStatus();
  });
  return sortSaveQueue;
}
document.getElementById("sort").addEventListener("change", () => {
  renderAll();
  return saveSort();
});

// What an online source returned, so the researcher knows how much was checked.
function sourceSummary(info) {
  if (!info) return "";
  if (info.name === "itkc") {
    return joinText(info.collections.map(c => t("source.itkc.collection", {
      name: t(`source.itkc.${c.code}`), records: numberText(c.records), total: numberText(c.total),
    }, c.total)));
  }
  if (info.name === "ndl") return summaryText("source.ndl.summary", info);
  if (info.name === "cbeta") return summaryText("source.cbeta.summary", info);
  if (info.name === "cyberseodang") return summaryText("source.cyberseodang.summary", info);
  if (info.name === "historydb") {
    const summary = t("source.historydb.summary", info);
    return info.site
      ? joinText([summary, t(`source.historydb.site.${info.site}`)])
      : summary;
  }
  if (info.name === "sillok") return summaryText("source.sillok.summary", info);
  if (info.name === "ith") return summaryText("source.ith.summary", info);
  if (info.name === "nahf") {
    const summary = summaryText("source.nahf.summary", info);
    return info.item_name ? joinText([summary, info.item_name]) : summary;
  }
  if (info.name === "vietdien") return summaryText("source.vietdien.summary", info);
  if (info.name === "sat") return summaryText("source.sat.summary", info);
  if (info.name === "aksarchive") return t("source.aksarchive.summary", info);
  if (info.name === "ships") {
    const summary = t("source.ships.summary", info);
    return info.database
      ? joinText([summary, t(`source.ships.database.${info.database}`)])
      : summary;
  }
  if (info.name === "engishiki") return t("source.engishiki.summary", info);
  if (info.name === "jicheng") return t("source.jicheng.summary", info);
  if (info.name === "thdl") return summaryText("source.thdl.summary", info);
  if (info.name === "csid") return summaryText("source.csid.summary", info);
  if (info.name === "cand") return summaryText("source.cand.summary", info);
  if (info.name === "kyudb") {
    const summary = summaryText("source.kyudb.summary", info);
    return info.collection
      ? joinText([summary, t(`source.kyudb.collection.${info.collection}`)])
      : summary;
  }
  if (info.name === "woodslip") return summaryText("source.woodslip.summary", info);
  if (info.name === "mokkanko") return summaryText("source.mokkanko.summary", info);
  if (info.name === "ryuoki") {
    const summary = summaryText("source.ryuoki.summary", info);
    return info.collection
      ? joinText([summary, t(`source.ryuoki.collection.${info.collection}`)])
      : summary;
  }
  if (info.name === "uigwe") return summaryText("source.uigwe.summary", info);
  if (info.name === "fosizhi") return summaryText("source.fosizhi.summary", info);
  if (info.name === "diary") return summaryText("source.diary.summary", info);
  if (info.name === "waks") return summaryText("source.waks.summary", info);
  if (info.name === "regional") return summaryText("source.regional.summary", info);
  if (info.name === "jozen") return summaryText("source.jozen.summary", info);
  if (info.name === "jurin") return summaryText("source.jurin.summary", info);
  if (info.name === "shinshu") return summaryText("source.shinshu.summary", info);
  if (info.name === "sinoryukyu") {
    const summary = summaryText("source.sinoryukyu.summary", info);
    return info.collection
      ? joinText([summary, t(`source.sinoryukyu.collection.${info.collection}`)])
      : summary;
  }
  if (info.name === "sinicacorp") {
    const summary = summaryText("source.sinicacorp.summary", info);
    return info.collection
      ? joinText([summary, t(`source.sinicacorp.collection.${info.collection}`)])
      : summary;
  }
  if (info.name === "huidian") return summaryText("source.huidian.summary", info);
  if (info.name === "nrich_epigraphy") return summaryText("source.nrich_epigraphy.summary", info);
  if (info.name === "nrich") {
    const coverage = info.coverage || {};
    const key = coverage.capped
      ? "source.nrich.summary_capped"
      : coverage.stopped_short
        ? "source.nrich.summary_short"
        : "source.nrich.summary";
    return t(key, {
      items: numberText(info.items),
      rows: numberText(coverage.rows ?? info.rows),
      cap: numberText(coverage.row_cap ?? 600),
      phrase: info.phrase,
    }, info.items);
  }
  if (info.name === "docusky") {
    const summary = summaryText("source.docusky.summary", info);
    return info.database && info.reviewed === false
      ? joinText([summary, docuskyUnreviewedName(info.database)])
      : summary;
  }
  return "";
}

// Counts a source summary may show; each is formatted for the interface language.
const SUMMARY_COUNTS = [
  "items", "total", "records", "books", "juans", "accepted", "excluded", "excerpt_items",
  "response_items", "occurrences", "variant_items", "huidian_total", "zeli_total",
];
// The count whose noun the English summary inflects; others are worded so that
// their noun does not follow the number. CBETA's "juan" does not inflect.
const SUMMARY_PLURAL = Object.freeze({
  ndl: "total", cyberseodang: "total", sillok: "total", nahf: "total", docusky: "total",
  ith: "items", vietdien: "items", sat: "items", thdl: "items", csid: "items",
  cand: "items", kyudb: "items", woodslip: "items", mokkanko: "items", ryuoki: "items",
  uigwe: "items",
  nrich_epigraphy: "items",
  sinoryukyu: "items",
  huidian: "items",
  jozen: "items",
  jurin: "items",
  shinshu: "items",
  diary: "items",
  regional: "items",
  sinicacorp: "items",
  waks: "items",
});
function summaryText(key, info) {
  const count = SUMMARY_PLURAL[info.name];
  return t(key, numberVars(info, ...SUMMARY_COUNTS), count ? info[count] : undefined);
}

let lastAnswers = []; // [{source, answer, request}] in panel order; null answers are pending
function makePanels(names) {
  document.getElementById("welcome-help").classList.add("is-hidden");
  const box = document.getElementById("panels");
  box.className = `panels n${names.length}`;
  box.replaceChildren(...names.map(name => {
    const panel = document.getElementById("panel").content.firstElementChild.cloneNode(true);
    panel.dataset.source = name;
    translate(panel);
    panel.querySelectorAll(".group").forEach((group, index) => {
      const toggle = group.querySelector(".group-toggle");
      const list = group.querySelector(".list");
      list.id = `results-${name}-${index}`;
      toggle.setAttribute("aria-controls", list.id);
      toggle.addEventListener("click", () => {
        setGroupExpanded(group, group.classList.contains("is-closed"));
      });
    });
    return panel;
  }));
}
const REFERENCE_SOURCES = Object.freeze({
  nrich: { label: "source.nrich.candidates", note: "source.nrich.candidate_note" },
  csid: { label: "source.csid.candidates", note: "source.csid.candidate_note" },
  cand: { label: "source.cand.candidates", note: "source.cand.candidate_note" },
  kyudb: { label: "source.kyudb.candidates", note: "source.kyudb.candidate_note" },
  woodslip: { label: "source.woodslip.candidates", note: "source.woodslip.candidate_note" },
  mokkanko: { label: "source.mokkanko.candidates", note: "source.mokkanko.candidate_note" },
  ryuoki: { label: "source.ryuoki.candidates", note: "source.ryuoki.candidate_note" },
  uigwe: { label: "source.uigwe.candidates", note: "source.uigwe.candidate_note" },
  fosizhi: { label: "source.fosizhi.candidates", note: "source.fosizhi.candidate_note" },
  diary: { label: "source.diary.candidates", note: "source.diary.candidate_note" },
  regional: { label: "source.regional.candidates", note: "source.regional.candidate_note" },
  jozen: { label: "source.jozen.candidates", note: "source.jozen.candidate_note" },
  jurin: { label: "source.jurin.candidates", note: "source.jurin.candidate_note" },
  shinshu: { label: "source.shinshu.candidates", note: "source.shinshu.candidate_note" },
  sinoryukyu: { label: "source.sinoryukyu.candidates", note: "source.sinoryukyu.candidate_note" },
  sinicacorp: { label: "source.sinicacorp.candidates", note: "source.sinicacorp.candidate_note" },
  waks: { label: "source.waks.candidates", note: "source.waks.candidate_note" },
  huidian: { label: "source.huidian.candidates", note: "source.huidian.candidate_note" },
  nrich_epigraphy: { label: "source.nrich_epigraphy.candidates", note: "source.nrich_epigraphy.candidate_note" },
});
const panelAnswers = new WeakMap();

// Every result panel repeats its panel-level controls (Retry this source, the
// sort-scope button, the official-search link, the continuation buttons) with
// the same visible text, so each one's accessible name also names the panel's
// source; otherwise a screen reader's control list offers a column of
// identical entries. The owner is the panel title, which renderPanel() writes
// before it draws any of these controls; a continuation redraw after an
// advance or apply reads the title already there. Writing the text and the
// name together keeps the visible text inside the name; a control whose text
// is written elsewhere keeps the name of its previous text. translate()
// rewrites the data-i18n text on a language change and renderAll() then
// redraws every panel through here. Without an owner the name is the visible
// text alone.
function setPanelControlText(panel, control, text) {
  control.textContent = text;
  const owner = panel.querySelector(".panel-title")?.textContent || "";
  control.setAttribute("aria-label", owner ? t("review.item_action", { item: owner, action: text }) : text);
}

function renderPanel(panel, name, answer, request) {
  if (typeof panelAnswers !== "undefined") panelAnswers.set(panel, answer);
  if (typeof reviewUI !== "undefined") reviewUI.bind(panel, answer);
  const owner = sourceName(name);
  panel.querySelector(".panel-title").textContent = owner;
  // Reading the live form here would relabel old results after an input edit.
  const query = panel.querySelector(".panel-query");
  if (query) {
    let modeKey = "", value = "";
    if (request?.mode === "words" && typeof request.query === "string") {
      modeKey = "search.single";
      value = request.query;
    } else if (request?.mode === "pair" && typeof request.first === "string" && typeof request.second === "string") {
      modeKey = "search.compound";
      value = t("results.query_pair", request);
    } else if (request?.mode === "pattern") {
      modeKey = "search.pattern";
      value = typeof request.expression === "string" && request.expression.trim()
        ? request.expression.trim()
        : (typeof request.pattern_file_name === "string" ? request.pattern_file_name : "");
    }
    query.classList.toggle("is-hidden", !modeKey);
    query.querySelector(".query-mode").textContent = modeKey ? t(modeKey) : "";
    query.querySelector(".query-value").textContent = value;
  }
  const status = panel.querySelector(".panel-status");
  const likely = panel.querySelector(".likely");
  const less = panel.querySelector(".less");
  const retry = panel.querySelector(".source-retry");
  if (retry) {
    setPanelControlText(panel, retry, t("search.retry_source"));
    retry.classList.toggle("is-hidden", Boolean(panel.dataset.stopped) || !retryableSourceError(answer));
    retry.disabled = searchBusy || normBusy || Boolean(panel.dataset.normalizationChanged);
    retry.onclick = () => retrySource(lastAnswers.findIndex(entry => entry.source === name));
  }
  const external = panel.querySelector(".external-source");
  if (external) {
    external.classList.add("is-hidden");
    const link = external.querySelector("a");
    link.removeAttribute("href");
    link.onclick = null;
  }
  const continuation = panel.querySelector(".panel-continuation");
  const sortScope = panel.querySelector(".panel-sort-scope");
  status.removeAttribute?.("title");
  if (answer && answer.stopped) {
    status.textContent = t("results.source_stopped");
    status.classList.remove("is-error");
    panel.classList.remove("is-loading");
    likely.classList.add("is-hidden");
    less.classList.add("is-hidden");
    if (continuation) continuation.classList.add("is-inactive");
    if (sortScope) sortScope.classList.add("is-inactive");
    return;
  }
  status.classList.toggle("is-error", Boolean(answer && answer.error));
  panel.classList.toggle("is-loading", !answer);
  if (!answer) {
    status.textContent = t("results.searching");
    likely.classList.add("is-hidden");
    less.classList.add("is-hidden");
    if (continuation) continuation.classList.add("is-inactive");
    if (sortScope) sortScope.classList.add("is-inactive");
    return;
  }
  if (answer.error) {
    status.textContent = errorText(answer.error, answer);
    likely.classList.add("is-hidden");
    less.classList.add("is-hidden");
    if (continuation) continuation.classList.add("is-inactive");
    if (sortScope) sortScope.classList.add("is-inactive");
    return;
  }
  // A text folder is named as in Sources (its folder name); the full path is
  // the line's tooltip rather than two wrapped lines in every result card.
  status.textContent = LOCAL_SOURCES.includes(name)
    ? t("library.folder", { n: numberText(textCount(localInfo(name))), folder: localLabel(name) })
    : sourceSummary(answer.source);
  if (LOCAL_SOURCES.includes(name) && localInfo(name)?.folder) status.title = localInfo(name).folder;
  if (answer.source?.external_only === true && external && EXTERNAL_ONLY_SOURCES.includes(name)) {
    likely.classList.add("is-hidden");
    less.classList.add("is-hidden");
    if (continuation) continuation.classList.add("is-inactive");
    if (sortScope) sortScope.classList.add("is-inactive");
    const link = external.querySelector("a");
    // A link without the reader's keyword must not promise search results.
    setPanelControlText(panel, link, t(name === "jicheng" ? "source.jicheng.open"
      : name === "historydb" ? "source.official_link" : "source.external.open"));
    link.href = answer.external_search_url;
    link.onclick = event => {
      event.preventDefault();
      openSourceLink(answer.external_search_url);
    };
    external.classList.remove("is-hidden");
    return;
  }
  likely.classList.remove("is-hidden");
  const isPattern = answer.mode === "pattern";
  let likelyLabel = isPattern
    ? "results.matched"
    : answer.mode === "pair"
      ? "results.likely"
      : "results.all";
  let lessLabel = isPattern ? "results.needs_review" : "results.less";
  if (name === "thdl") likelyLabel = "source.thdl.candidates";
  if (name === "cyberseodang") {
    likelyLabel = "source.cyberseodang.checked";
    lessLabel = "source.cyberseodang.unchecked";
    if (!panel.dataset.received) less.classList.remove("is-closed");
  }
  const referenceOnly = Object.prototype.hasOwnProperty.call(REFERENCE_SOURCES, name);
  if (referenceOnly) {
    lessLabel = REFERENCE_SOURCES[name].label;
    if (!panel.dataset.received) less.classList.remove("is-closed");
  }
  const lessNote = less.querySelector(".group-note");
  if (lessNote) {
    const noteKey = referenceOnly ? REFERENCE_SOURCES[name].note : isPattern ? "results.dsl_note" : "";
    lessNote.textContent = noteKey ? t(noteKey) : "";
    lessNote.classList.toggle("is-hidden", !noteKey);
  }
  panel.querySelectorAll(".group").forEach(group => {
    group.querySelector(".group-toggle").setAttribute("aria-expanded", String(!group.classList.contains("is-closed")));
  });
  panel.dataset.received = "true";
  const entry = (typeof lastAnswers !== "undefined" && Array.isArray(lastAnswers)
    ? (lastAnswers.find(e => e.source === name && e.answer === answer) || lastAnswers.find(e => e.source === name))
    : null) || { source: name, answer, request };
  const dateStats = typeof panelDateStats === "function" ? panelDateStats(answer) : null;
  const panelSort = typeof effectivePanelSort === "function" ? effectivePanelSort(name, entry, dateStats) : null;
  if (typeof renderPanelSortScope === "function") renderPanelSortScope(panel, name, entry, dateStats);
  if (answer.session) {
    renderSessionContinuation(panel, entry);
    fillSessionGroup(likely, entry, "likely", likelyLabel, false, referenceOnly, owner);
    fillSessionGroup(less, entry, "less", lessLabel, referenceOnly, false, owner);
  } else {
    if (typeof renderPageContinuation === "function") {
      renderPageContinuation(panel, entry);
    } else if (continuation) {
      continuation.classList.add("is-hidden");
    }
    if (answer.pagination) {
      fillSessionGroup(likely, entry, "likely", likelyLabel, false, referenceOnly, owner);
      fillSessionGroup(less, entry, "less", lessLabel, referenceOnly, false, owner);
    } else {
      fill(likely, panelSort === "source" ? (answer.likely || []) : sorted(answer.likely || []), likelyLabel, false, referenceOnly, owner);
      fill(less, panelSort === "source" ? (answer.less || []) : sorted(answer.less || []), lessLabel, referenceOnly, false, owner);
    }
  }
  if (referenceOnly) likely.classList.add("is-hidden");
}
function renderAll() {
  const panels = [...document.querySelectorAll("#panels > .panel")];
  lastAnswers.forEach(({ source, answer, request }, index) => {
    if (panels[index]) renderPanel(panels[index], source, answer, request);
  });
}

const DATE_KIND_KEYS = Object.freeze({
  published: "sort.date_kind.published",
  author_life: "sort.date_kind.author_life",
  dynasty: "sort.date_kind.dynasty",
  source_date: "sort.date_kind.source_date",
});

const SERVER_SORT_BASIS_KEYS = Object.freeze({
  dynasty: "sort.date_kind.dynasty",
  annals_order: "sort.date_kind.annals_order",
});

function globalSortOrder() {
  return typeof document !== "undefined" && typeof document.getElementById === "function"
    ? (document.getElementById("sort")?.value || "source")
    : "source";
}

function panelDateStats(answer) {
  return resultState.panelDateStats(answer);
}

function effectivePanelSort(source, entry, stats) {
  const isLocal = typeof LOCAL_SOURCES !== "undefined" && LOCAL_SOURCES.includes(source);
  return resultState.effectivePanelSort(globalSortOrder(), isLocal, entry, stats);
}

function renderPanelSortScope(panel, source, entry, stats) {
  const scopeEl = panel.querySelector(".panel-sort-scope");
  if (!scopeEl) return;
  const noteEl = scopeEl.querySelector(".panel-sort-note");
  const btnEl = scopeEl.querySelector(".panel-sort-toggle");
  const setNoteText = next => {
    if (!noteEl) return;
    if (typeof setLiveStatusText === "function") setLiveStatusText(noteEl, next, { reannounce: Boolean(next) });
    else noteEl.textContent = next;
  };
  const order = globalSortOrder();
  const isLocal = typeof LOCAL_SOURCES !== "undefined" && LOCAL_SOURCES.includes(source);
  scopeEl.classList.remove("is-partial-active");
  scopeEl.classList.remove("is-server-sorted");
  if (btnEl) {
    btnEl.disabled = false;
    btnEl.classList?.remove?.("is-server-requery");
  }
  const serverSort = !isLocal ? (entry?.answer?.server_sort || null) : null;
  if (serverSort) {
    const supported = Array.isArray(serverSort.supported) ? serverSort.supported : [];
    const basisKey = Object.prototype.hasOwnProperty.call(SERVER_SORT_BASIS_KEYS, serverSort.basis)
      ? SERVER_SORT_BASIS_KEYS[serverSort.basis]
      : "";
    const basis = basisKey ? t(basisKey) : "";
    const busy = Boolean(panel.dataset?.normalizationChanged || panel.dataset?.stopped)
      || (typeof normBusy === "boolean" && normBusy) || (typeof searchBusy === "boolean" && searchBusy);
    const findEntryIndex = () => {
      if (typeof lastAnswers === "undefined" || !Array.isArray(lastAnswers)) return -1;
      const exact = lastAnswers.indexOf(entry);
      return exact >= 0 ? exact : lastAnswers.findIndex(item => item.source === source);
    };
    if (order === "source") {
      if (serverSort.applied === serverSort.default || !supported.includes("source")) {
        scopeEl.classList.add("is-inactive");
        setNoteText("");
        if (btnEl) {
          btnEl.classList.add("is-hidden");
          btnEl.onclick = null;
        }
        return;
      }
      scopeEl.classList.remove("is-inactive");
      setNoteText(t("sort.server_stale_source"));
      if (btnEl) {
        setPanelControlText(panel, btnEl, t("sort.server_requery_source"));
        btnEl.classList.remove("is-hidden");
        btnEl.classList?.add?.("is-server-requery");
        btnEl.disabled = busy;
        btnEl.onclick = () => {
          if (typeof requerySourceSort === "function") requerySourceSort(findEntryIndex(), "source");
        };
      }
      return;
    }
    if (order === "era" || order === "era-desc") {
      const hasAny = (stats?.total || 0) > 0 || (entry?.answer?.source?.total || 0) > 0;
      if (!hasAny) {
        scopeEl.classList.add("is-inactive");
        setNoteText("");
        if (btnEl) {
          btnEl.classList.add("is-hidden");
          btnEl.onclick = null;
        }
        return;
      }
      scopeEl.classList.remove("is-inactive");
      if (serverSort.applied === order) {
        scopeEl.classList.add("is-server-sorted");
        setNoteText(t(
          order === "era" ? "sort.server_applied_asc" : "sort.server_applied_desc",
          { basis }
        ));
        if (btnEl) {
          btnEl.classList.add("is-hidden");
          btnEl.onclick = null;
        }
        return;
      }
      if (supported.includes(order)) {
        setNoteText(t(
          order === "era" ? "sort.server_available_asc" : "sort.server_available_desc",
          { basis }
        ));
        if (btnEl) {
          setPanelControlText(panel, btnEl, t("sort.server_requery"));
          btnEl.classList.remove("is-hidden");
          btnEl.classList?.add?.("is-server-requery");
          btnEl.disabled = busy;
          btnEl.onclick = () => {
            if (typeof requerySourceSort === "function") requerySourceSort(findEntryIndex(), order);
          };
        }
        return;
      }
      setNoteText(t("sort.server_asc_only", { basis }));
      if (btnEl) {
        btnEl.classList.add("is-hidden");
        btnEl.onclick = null;
      }
      return;
    }
  }
  if (
    isLocal
    || (order !== "era" && order !== "era-desc")
    || !stats
    || stats.total === 0
  ) {
    scopeEl.classList.add("is-inactive");
    setNoteText("");
    if (btnEl) {
      btnEl.classList.add("is-hidden");
      btnEl.onclick = null;
    }
    return;
  }
  scopeEl.classList.remove("is-inactive");
  const kindKey = stats.kinds.length === 1 && Object.prototype.hasOwnProperty.call(DATE_KIND_KEYS, stats.kinds[0])
    ? DATE_KIND_KEYS[stats.kinds[0]]
    : "";
  const fmt = value => (typeof numberText === "function" ? numberText(value) : String(value));
  if (stats.dated === 0) {
    setNoteText(t("sort.online_no_dates"));
    scopeEl.classList.remove("is-partial-active");
    if (btnEl) {
      btnEl.classList.add("is-hidden");
      btnEl.onclick = null;
    }
    return;
  }
  if (entry?.sortReceivedOptIn) {
    setNoteText(kindKey
      ? t("sort.online_partial_active_kind", { dated: fmt(stats.dated), received: fmt(stats.total), kind: t(kindKey) })
      : t("sort.online_partial_active", { dated: fmt(stats.dated), received: fmt(stats.total) }));
    scopeEl.classList.add("is-partial-active");
    if (btnEl) {
      setPanelControlText(panel, btnEl, t("sort.online_restore_source"));
      btnEl.classList.remove("is-hidden");
      btnEl.onclick = () => {
        entry.sortReceivedOptIn = false;
        panel.querySelectorAll(".group").forEach(group => { group.dataset.start = "0"; });
        renderPanel(panel, source, entry.answer, entry.request);
      };
    }
    return;
  }
  setNoteText(kindKey
    ? t("sort.online_kept_source_kind", { dated: fmt(stats.dated), received: fmt(stats.total), kind: t(kindKey) })
    : t("sort.online_kept_source", { dated: fmt(stats.dated), received: fmt(stats.total) }));
  scopeEl.classList.remove("is-partial-active");
  if (btnEl) {
    setPanelControlText(panel, btnEl, t("sort.online_apply_received", { received: fmt(stats.total) }));
    btnEl.classList.remove("is-hidden");
    btnEl.onclick = () => {
      entry.sortReceivedOptIn = true;
      panel.querySelectorAll(".group").forEach(group => { group.dataset.start = "0"; });
      renderPanel(panel, source, entry.answer, entry.request);
    };
  }
}

form.addEventListener("keydown", event => {
  if (event.key !== "Enter" || event.target.tagName !== "INPUT") return;
  // IME composition confirms with Enter; do not submit the search mid-composition.
  if (event.isComposing || event.keyCode === 229) event.preventDefault();
});
function retryableSourceError(answer) {
  return searchLifecycle.retryable(answer);
}

function setStatusKey(key, { preserveExternal = false } = {}) {
  const status = document.getElementById("status");
  // Imports share this status region. A late search finalizer must yield if
  // another operation has replaced the last text this run wrote.
  if (preserveExternal && activeRun && status && status.textContent !== activeRun.statusText) {
    terminalStatusKey = "";
    return;
  }
  terminalStatusKey = key;
  if (status) {
    status.textContent = key ? t(key) : "";
    if (activeRun) activeRun.statusText = status.textContent;
    status.classList?.remove?.("is-error");
  }
  if (typeof syncResultsBar === "function") syncResultsBar();
}

// Re-word active/terminal search state after a locale change without touching a
// validation message that has no run behind it.
function syncSearchStatus() {
  const status = document.getElementById("status");
  if (!status) return;
  const run = typeof activeRun === "undefined" ? null : activeRun;
  if (run && status.textContent !== run.statusText) {
    terminalStatusKey = "";
    return;
  }
  if (run && !run.finished) {
    if (run.stopRequested) {
      setStatusKey(run.stopAck === "failed" ? "results.stop_unconfirmed" : "results.stopping");
    }
    return;
  }
  if (terminalStatusKey) {
    setStatusKey(terminalStatusKey);
  }
}

function beginSearchRun(version, entries) {
  const run = searchLifecycle.start(version, entries);
  activeRun = run;
  searchBusy = true;
  terminalStatusKey = "";
  return run;
}
function trackPending(run) {
  const token = searchLifecycle.track(run);
  searchBusy = true;
  return token;
}
function settlePending(run, token) {
  if (!run || !token) return;
  run.pending.delete(token);
  maybeFinishRun(run);
}
function finishRun(run) {
  if (!run || run.finished || activeRun !== run) return;
  run.finished = true;
  searchBusy = false;
  terminalStatusKey = searchLifecycle.terminalStatus(run, searchVersion);
  setStatusKey(terminalStatusKey, { preserveExternal: true });
  if (run.cleared) {
    lastAnswers = [];
    activeRun = null;
  }
  syncSearchButton();
  globalThis.workspaceUI?.finish(run);
}
function maybeFinishRun(run) {
  if (searchLifecycle.canFinish(run, activeRun)) finishRun(run);
}

// Stop request: mark pending entries informational, invalidate the generation,
// and wait for both the calls and the bridge acknowledgement before unlocking.
async function requestSearchStop({ fromClear = false } = {}) {
  const run = typeof activeRun === "undefined" ? null : activeRun;
  if (!searchLifecycle.requestStop(run, fromClear)) return false;
  document.querySelectorAll("#panels > .panel").forEach(panel => { panel.dataset.stopped = "true"; });
  try {
    if (typeof renderAll === "function") renderAll();
  } catch {
    // A panel rendering failure must not skip generation invalidation or the
    // acknowledgement wait; the run still has to drain and unlock safely.
  }
  setStatusKey("results.stopping");
  syncSearchButton();
  const generation = ++searchVersion;
  let ack = false;
  try {
    const apiObject = typeof api === "function" ? api() : null;
    ack = apiObject && typeof apiObject.invalidate_searches === "function"
      ? await apiObject.invalidate_searches(generation)
      : false;
  } catch {
    ack = false;
  }
  // The stop ack may arrive after another run took ownership; never let this
  // run overwrite that run's state.
  if (activeRun !== run || run.finished) return true;
  run.stopAck = ack === true ? "confirmed" : "failed";
  if (run.stopAck === "failed") setStatusKey("results.stop_unconfirmed", { preserveExternal: true });
  maybeFinishRun(run);
  return true;
}

async function receiveSource(run, entry, index, token) {
  try {
    if (!searchLifecycle.accepts(run, activeRun, searchVersion)) return;
    const source = entry.source;
    let answer;
    if (source === "itkc" && typeof api === "function" && typeof api().start_itkc_search === "function") {
      sessionPageCache.clear();
      try {
        const meta = await api().start_itkc_search(entry.request);
        if (meta && meta.error && !meta.id) {
          answer = { error: meta.error };
        } else if (meta) {
          answer = {
            source: meta.source,
            mode: entry.request.mode,
            session: {
              id: meta.id,
              state: meta.state,
              revision: meta.revision,
              displayedRevision: meta.revision,
              completed: meta.completed,
              total: meta.total,
              next_collection: meta.next_collection,
              counts: meta.counts,
              displayedCounts: { ...meta.counts },
              datedCounts: meta.dated_counts || null,
              displayedDatedCounts: meta.dated_counts ? { ...meta.dated_counts } : null,
              eraKinds: Array.isArray(meta.era_kinds) ? [...meta.era_kinds] : [],
              displayedEraKinds: Array.isArray(meta.era_kinds) ? [...meta.era_kinds] : [],
              warnings: meta.warnings || [],
              error: meta.error,
            },
          };
          if (meta.state === "failed" && meta.error) {
            answer.error = meta.error;
          }
        } else {
          answer = { error: "source_internal" };
        }
      } catch {
        answer = { error: "network" };
      }
    } else {
      try {
        const bridge = api();
        answer = typeof bridge.result_snapshot_page === "function"
          ? await bridge.search(entry.request, true) : await bridge.search(entry.request);
      } catch {
        answer = { error: "network" };
      }
    }
    if (!searchLifecycle.accepts(run, activeRun, searchVersion)) return;
    // A first search may have loaded this saved slot; refresh its count before
    // the panel words the source line.
    if (LOCAL_SOURCES.includes(source)) {
      try {
        const refreshed = await api().local_libraries();
        if (!searchLifecycle.accepts(run, activeRun, searchVersion)) return;
        localState = refreshed;
        updateSource();
      } catch {
        // Keep the counts already on screen; the search answer is still valid.
      }
    }
    if (!searchLifecycle.accepts(run, activeRun, searchVersion)) return;
    entry.answer = answer;
    const panel = document.querySelectorAll("#panels > .panel")[index];
    if (panel) renderPanel(panel, source, answer, entry.request);
  } catch (error) {
    run.presentationFailed = true;
    throw error;
  } finally {
    settlePending(run, token);
  }
}
function retrySource(index) {
  return rerunSource(index);
}

function requerySourceSort(index, targetSort) {
  return rerunSource(index, targetSort);
}

async function rerunSource(index, targetSort) {
  const run = activeRun;
  const entry = lastAnswers[index];
  if (!searchLifecycle.restartSource(run, entry, searchVersion, lastAnswers, searchBusy || normBusy, targetSort)) return;
  searchBusy = true;
  try {
    setStatusKey("");
    syncSearchButton();
    const panel = document.querySelectorAll("#panels > .panel")[index];
    if (targetSort !== undefined) {
      panel?.querySelectorAll?.(".group")?.forEach?.(group => { group.dataset.start = "0"; });
    }
    if (panel) renderPanel(panel, entry.source, null, entry.request);
    const token = trackPending(run);
    await receiveSource(run, entry, index, token);
  } catch (error) {
    run.presentationFailed = true;
    maybeFinishRun(run);
    throw error;
  }
}

const sessionPageCache = new Map();

function sessionPageKey(sessionId, revision, sort, group, start) {
  return `${sessionId}:${revision}:${sort}:${group}:${start}`;
}

function fillSessionGroup(section, entry, group, labelKey, keepVisibleWhenEmpty = false, keepHidden = false, owner = "") {
  section._sessionLoadToken = null;
  section.setAttribute("aria-busy", "false");
  const list = section.querySelector(".list");
  const navigation = section.querySelector(".result-pages");
  const pageErrorEl = section.querySelector(".page-error");
  const loadingEl = section.querySelector(".page-loading");
  setPageError(pageErrorEl, "");
  if (loadingEl) {
    if (typeof setLiveStatusText === "function") setLiveStatusText(loadingEl, "");
    else loadingEl.textContent = "";
  }

  const answer = entry.answer;
  const session = answer?.session;
  const snapshotId = session?.id ?? answer?.snapshot_id;
  const displayedRev = session ? (session.displayedRevision ?? session.revision) : 0;
  const counts = session?.displayedCounts ?? answer?.pagination?.counts;
  const total = counts?.[group] || 0;
  const sortSelect = typeof document !== "undefined" && typeof document.getElementById === "function"
    ? document.getElementById("sort") : null;
  const currentSort = typeof effectivePanelSort === "function"
    ? effectivePanelSort(
      entry.source,
      entry,
      typeof panelDateStats === "function" ? panelDateStats(entry.answer) : null
    )
    : (sortSelect ? sortSelect.value : "source");
  const currentLang = typeof currentLanguage === "string" ? currentLanguage : "en";

  list.replaceChildren();
  labelGroup(section, labelKey, owner, total);
  section.classList.toggle("is-hidden", keepHidden || (!keepVisibleWhenEmpty && total === 0 && section.classList.contains("less")));

  if (!total) {
    resultPages.delete(section);
    const jumpEl = section.querySelector(".jump");
    if (jumpEl) jumpEl.hidden = true;
    const jumpTo = section.querySelector(".jump-to");
    if (jumpTo) jumpTo.onkeydown = null;
    const jumpBtn = section.querySelector(".jump-go");
    if (jumpBtn) jumpBtn.onclick = null;
    if (navigation) navigation.hidden = true;
    section.dataset.start = "0";
    section.dataset.shown = String(PAGE);
    const empty = document.createElement("p");
    empty.className = "card none";
    empty.textContent = t("results.none");
    list.appendChild(empty);
    return;
  }

  let start = 0, shown = 0;
  const loadSessionPage = async (targetStart, move) => {
    section._sessionLoadToken = null;
    section.setAttribute("aria-busy", "false");
    if (loadingEl) {
      if (typeof setLiveStatusText === "function") setLiveStatusText(loadingEl, "");
      else loadingEl.textContent = "";
    }
    const bounds = resultState.pageRange(targetStart, total, PAGE);
    start = bounds.start;
    shown = bounds.shown;
    section.dataset.start = String(start);
    section.dataset.shown = String(shown);
    syncPageControls(section, navigation, bounds);

    if (section.isConnected === false || section.classList.contains("is-closed") || section.classList.contains("is-hidden")) {
      page.dirty = true;
      return;
    }

    page.dirty = false;
    const cacheKey = sessionPageKey(snapshotId, displayedRev, currentSort, group, start);
    if (sessionPageCache.has(cacheKey)) {
      const rows = sessionPageCache.get(cacheKey);
      sessionPageCache.delete(cacheKey);
      sessionPageCache.set(cacheKey, rows);
      list.replaceChildren(...rows.map((row, i) => card(row, start + i + 1, section)));
      setPageError(pageErrorEl, "");
      if (move) section.scrollIntoView?.({ block: "start" });
      return;
    }

    const reqToken = {};
    section._sessionLoadToken = reqToken;

    try {
      setPageError(pageErrorEl, "");
      section.setAttribute("aria-busy", "true");
      if (loadingEl) {
        const loadingText = t("sources.loading");
        if (typeof setLiveStatusText === "function") setLiveStatusText(loadingEl, loadingText);
        else loadingEl.textContent = loadingText;
      }
      list.replaceChildren();
      const apiObj = typeof api === "function" ? api() : null;
      const res = session
        ? await apiObj.itkc_search_page(snapshotId, displayedRev, group, start, currentSort)
        : await apiObj.result_snapshot_page(snapshotId, group, start, currentSort);

      if (section._sessionLoadToken !== reqToken) return;
      if (section.isConnected === false || !lastAnswers.includes(entry)) return;
      if (entry.answer !== answer) return;
      if (session && (session.displayedRevision ?? session.revision) !== displayedRev) return;
      const liveSort = typeof effectivePanelSort === "function"
        ? effectivePanelSort(
          entry.source,
          entry,
          typeof panelDateStats === "function" ? panelDateStats(entry.answer) : null
        )
        : (typeof document !== "undefined" && typeof document.getElementById === "function"
          ? (document.getElementById("sort")?.value || "source") : "source");
      if (liveSort !== currentSort) return;
      if ((typeof currentLanguage === "string" ? currentLanguage : "en") !== currentLang) return;

      if (res && res.error) {
        page.dirty = true;
        setPageError(pageErrorEl, errorText(res.error, res) || t("itkc.page_error"), () => showSessionPage(start));
        return;
      }

      const rows = (res && Array.isArray(res.rows)) ? res.rows : [];
      sessionPageCache.set(cacheKey, rows);
      // Only a few visible/adjacent slices belong in JavaScript. Python owns
      // the full session; revisiting an evicted slice is a local bridge read.
      while (sessionPageCache.size > 4) sessionPageCache.delete(sessionPageCache.keys().next().value);
      list.replaceChildren(...rows.map((row, i) => card(row, start + i + 1, section)));
      setPageError(pageErrorEl, "");
      if (move) section.scrollIntoView?.({ block: "start" });
    } catch {
      if (section._sessionLoadToken !== reqToken) return;
      if (section.isConnected === false || !lastAnswers.includes(entry) || entry.answer !== answer) return;
      page.dirty = true;
      setPageError(pageErrorEl, t("itkc.page_error"), () => showSessionPage(start));
    } finally {
      if (section._sessionLoadToken === reqToken) {
        section.setAttribute("aria-busy", "false");
        if (loadingEl) {
          if (typeof setLiveStatusText === "function") setLiveStatusText(loadingEl, "");
          else loadingEl.textContent = "";
        }
      }
    }
  };

  // The pager already displays the new range while its cards are in flight.
  // A jump into that range must wait for the same read.
  const showSessionPage = (targetStart, move = false) => {
    page.loading = loadSessionPage(targetStart, move);
  };
  const page = { dirty: true, render: () => { if (page.dirty) showSessionPage(start); } };
  resultPages.set(section, page);

  if (navigation) {
    const prev = navigation.querySelector(".page-previous");
    if (prev) {
      prev.onclick = () => {
        section._sessionJumpToken = null;
        if (start > 0) showSessionPage(Math.max(0, start - PAGE), true);
      };
    }
    const next = navigation.querySelector(".page-next");
    if (next) {
      next.onclick = () => {
        section._sessionJumpToken = null;
        if (shown < total) showSessionPage(shown, true);
      };
    }
  }

  showSessionPage(section.dataset.start);

  setupJump(section, total, async (number, origin) => {
    const jumpToken = {};
    section._sessionJumpToken = jumpToken;
    const targetStart = pageStartFor(number);
    if (page.dirty || targetStart < start || targetStart >= shown) {
      showSessionPage(targetStart);
    }
    await page.loading;
    if (section._sessionJumpToken !== jumpToken || resultPages.get(section) !== page) return;
    showJumpTarget(section, page, list, number, origin);
  });
}

function renderSessionContinuation(panel, entry) {
  const continuation = panel.querySelector(".panel-continuation");
  if (!continuation) return;
  const statusEl = continuation.querySelector(".continuation-status");
  const setContStatus = (next, isError = false) => {
    if (!statusEl) return;
    if (typeof setLiveStatusText === "function") setLiveStatusText(statusEl, next, { reannounce: Boolean(next) });
    else statusEl.textContent = next;
    statusEl.classList.toggle("is-error", isError);
  };
  const session = entry.answer?.session;
  if (!session) {
    continuation.classList.add("is-inactive");
    setContStatus("");
    return;
  }
  continuation.dataset.continuation = "session";
  continuation.classList.remove("is-inactive");
  const scopeEl = continuation.querySelector(".continuation-scope");
  if (scopeEl) scopeEl.textContent = t("itkc.scope_hint");

  const progressEl = continuation.querySelector(".continuation-progress");
  if (progressEl) {
    progressEl.textContent = t("itkc.progress", { completed: numberText(session.completed), total: numberText(session.total) });
  }

  const advanceBtn = continuation.querySelector(".continuation-advance");
  const applyBtn = continuation.querySelector(".continuation-apply");
  const retryBtn = continuation.querySelector(".continuation-retry");

  const isStopped = Boolean(panel.dataset.stopped) || session.state === "cancelled";
  if (isStopped || panel.dataset.normalizationChanged) {
    if (applyBtn) {
      applyBtn.classList.add("is-hidden");
      applyBtn.disabled = true;
      applyBtn.onclick = null;
    }
    if (advanceBtn) {
      advanceBtn.classList.add("is-hidden");
      advanceBtn.disabled = true;
    }
    if (retryBtn) retryBtn.classList.add("is-hidden");
    setContStatus(isStopped ? t("results.stopped") : "", false);
    return;
  }

  const displayedRev = session.displayedRevision ?? session.revision;
  const hasUnapplied = session.revision > displayedRev;
  if (hasUnapplied && applyBtn) {
    const dispTotal = (session.displayedCounts?.likely || 0) + (session.displayedCounts?.less || 0);
    const curTotal = (session.counts?.likely || 0) + (session.counts?.less || 0);
    const diff = curTotal - dispTotal;
    setPanelControlText(panel, applyBtn, diff > 0 ? t("itkc.apply", { n: numberText(diff) }) : t("itkc.apply_same"));
    applyBtn.classList.remove("is-hidden");
    applyBtn.disabled = Boolean(session.advancing);
    applyBtn.onclick = () => applySessionResults(entry, panel);
  } else if (applyBtn) {
    applyBtn.classList.add("is-hidden");
    applyBtn.onclick = null;
  }

  const isComplete = session.completed >= session.total || session.state === "complete";

  if (session.advancing) {
    if (advanceBtn) {
      setPanelControlText(panel, advanceBtn, t("itkc.advance"));
      advanceBtn.classList.remove("is-hidden");
      advanceBtn.disabled = true;
    }
    if (retryBtn) retryBtn.classList.add("is-hidden");
    const c = { code: session.next_collection };
    const nextName = c.code ? t(`source.itkc.${c.code}`) : "";
    setContStatus(t("itkc.advancing", { name: nextName }), false);
    return;
  }

  if (session.advanceError) {
    const isCap = session.advanceError === "source_cap";
    if (advanceBtn) {
      advanceBtn.classList.add("is-hidden");
    }
    setContStatus(errorText(session.advanceError, entry.answer), true);
    if (retryBtn) {
      if (isCap) {
        retryBtn.classList.add("is-hidden");
      } else {
        const c = { code: session.next_collection };
        const nextName = c.code ? t(`source.itkc.${c.code}`) : "";
        setPanelControlText(panel, retryBtn, t("itkc.advance_retry", { name: nextName }));
        retryBtn.classList.remove("is-hidden");
        retryBtn.disabled = searchBusy;
        retryBtn.onclick = () => advanceItkcSession(entry, panel);
      }
    }
    return;
  }

  if (retryBtn) retryBtn.classList.add("is-hidden");

  if (isComplete) {
    if (advanceBtn) advanceBtn.classList.add("is-hidden");
    setContStatus(t("itkc.complete", { total: numberText(session.total) }), false);
  } else {
    // Paused state
    if (advanceBtn) {
      advanceBtn.classList.remove("is-hidden");
      advanceBtn.disabled = searchBusy;
      setPanelControlText(panel, advanceBtn, t("itkc.advance"));
      advanceBtn.title = t("itkc.advance_hint");
      advanceBtn.onclick = () => advanceItkcSession(entry, panel);
    }
    const c = { code: session.next_collection };
    const nextName = c.code ? t(`source.itkc.${c.code}`) : "";
    setContStatus(t("itkc.paused", { next: nextName }), false);
  }
}

async function advanceItkcSession(entry, panel) {
  const session = entry.answer?.session;
  if (!session || session.state === "cancelled" || session.completed >= session.total) return;
  if (session.advancing) return;
  return advanceContinuation(entry, panel, session, {
    render: renderSessionContinuation,
    method: "advance_itkc_search",
    fetchNext: (apiObj, gen) => apiObj.advance_itkc_search(session.id, gen),
    applyResponse(res) {
      if (res?.id === session.id) {
        session.state = res.state;
        session.revision = res.revision;
        session.completed = res.completed;
        session.next_collection = res.next_collection;
        session.counts = res.counts;
        session.datedCounts = res.dated_counts || null;
        session.eraKinds = Array.isArray(res.era_kinds) ? [...res.era_kinds] : [];
        session.source = res.source;
        session.advanceError = res.state === "failed" ? res.error : null;
      } else if (res && res.error) {
        if (res.error === "source_cap") {
          session.state = "failed";
          session.error = res.error;
          session.advanceError = res.error;
        } else {
          session.advanceError = res.error;
        }
      } else {
        session.advanceError = "source_internal";
      }
    },
  });
}

function applySessionResults(entry, panel) {
  if (panel?.dataset.stopped || panel?.dataset.normalizationChanged || normBusy) return;
  const session = entry.answer?.session;
  if (!session || session.state === "cancelled") return;
  session.displayedRevision = session.revision;
  session.displayedCounts = { ...session.counts };
  session.displayedDatedCounts = session.datedCounts ? { ...session.datedCounts } : null;
  session.displayedEraKinds = Array.isArray(session.eraKinds) ? [...session.eraKinds] : [];
  if (session.source) {
    entry.answer.source = session.source;
  }
  renderPanel(panel, entry.source, entry.answer, entry.request);
}

function renderPageContinuation(panel, entry) {
  const continuation = panel.querySelector(".panel-continuation");
  if (!continuation) return;
  const statusEl = continuation.querySelector(".continuation-status");
  const setContStatus = (next, isError = false) => {
    if (!statusEl) return;
    if (typeof setLiveStatusText === "function") setLiveStatusText(statusEl, next, { reannounce: Boolean(next) });
    else statusEl.textContent = next;
    statusEl.classList.toggle("is-error", isError);
  };
  const cont = entry.answer?.continuation;
  const reviewed = entry.answer?.source?.reviewed !== false;
  if (!cont || cont.mode !== "page" || !reviewed || (cont.max_pages || 1) <= 1) {
    delete continuation.dataset.continuation;
    continuation.classList.add("is-inactive");
    setContStatus("");
    return;
  }
  continuation.dataset.continuation = "page";
  continuation.classList.remove("is-inactive");
  const fmt = value => (typeof numberText === "function" ? numberText(value) : String(value));
  const busy = typeof searchBusy !== "undefined" ? Boolean(searchBusy) : false;

  const scopeEl = continuation.querySelector(".continuation-scope");
  if (scopeEl) {
    scopeEl.textContent = t("continuation.page_scope", {
      size: fmt(cont.page_size || 50),
      max: fmt(cont.max_pages || 5),
    });
  }

  const progressEl = continuation.querySelector(".continuation-progress");
  if (progressEl) {
    progressEl.textContent = t("continuation.page_progress", {
      page: fmt(cont.page || 1),
      max: fmt(cont.max_pages || 5),
      checked: fmt(cont.records || 0),
      total: fmt(cont.total || 0),
    });
  }

  const advanceBtn = continuation.querySelector(".continuation-advance");
  const applyBtn = continuation.querySelector(".continuation-apply");
  const retryBtn = continuation.querySelector(".continuation-retry");

  const isStopped = Boolean(panel.dataset.stopped);
  if (isStopped || panel.dataset.normalizationChanged) {
    if (applyBtn) { applyBtn.classList.add("is-hidden"); applyBtn.disabled = true; applyBtn.onclick = null; }
    if (advanceBtn) { advanceBtn.classList.add("is-hidden"); advanceBtn.disabled = true; }
    if (retryBtn) retryBtn.classList.add("is-hidden");
    setContStatus(isStopped ? t("results.stopped") : "", false);
    return;
  }

  const pending = cont.pendingPage;
  if (pending && applyBtn) {
    const diff = (pending.likely?.length || 0) + (pending.less?.length || 0);
    setPanelControlText(panel, applyBtn, diff > 0
      ? t("continuation.page_apply", { n: fmt(diff) })
      : t("continuation.page_apply_same"));
    applyBtn.classList.remove("is-hidden");
    applyBtn.disabled = Boolean(cont.advancing || cont.applying);
    applyBtn.onclick = () => applyDocuSkyPage(entry, panel);
  } else if (applyBtn) {
    applyBtn.classList.add("is-hidden");
    applyBtn.onclick = null;
  }

  const atLimit = (cont.page || 1) >= (cont.max_pages || 5);
  const atEnd = !cont.has_more && !atLimit;
  const nextNum = (cont.page || 1) + 1;

  if (cont.advancing) {
    if (advanceBtn) {
      advanceBtn.classList.remove("is-hidden");
      advanceBtn.disabled = true;
      setPanelControlText(panel, advanceBtn, t("continuation.page_next", { next: fmt(nextNum), max: fmt(cont.max_pages || 5) }));
    }
    if (retryBtn) retryBtn.classList.add("is-hidden");
    setContStatus(t("continuation.page_loading", { next: fmt(nextNum), max: fmt(cont.max_pages || 5) }), false);
    return;
  }

  if (pending) {
    if (advanceBtn) { advanceBtn.classList.add("is-hidden"); advanceBtn.disabled = true; }
    if (retryBtn) retryBtn.classList.add("is-hidden");
    if (cont.advanceError) {
      setContStatus(errorText(cont.advanceError, entry.answer), true);
    } else {
      setContStatus(t("continuation.page_ready", { page: fmt(pending.continuation?.page || nextNum) }), false);
    }
    return;
  }

  if (cont.advanceError) {
    const isTerminal = cont.advanceError === "page_repeated" || cont.advanceError === "source_cap" || cont.stoppedRepeated;
    if (advanceBtn) advanceBtn.classList.add("is-hidden");
    setContStatus(errorText(cont.advanceError, entry.answer), true);
    if (retryBtn) {
      if (isTerminal) {
        retryBtn.classList.add("is-hidden");
      } else {
        setPanelControlText(panel, retryBtn, t("continuation.page_retry", { page: fmt(nextNum), max: fmt(cont.max_pages || 5) }));
        retryBtn.classList.remove("is-hidden");
        retryBtn.disabled = busy;
        retryBtn.onclick = () => advanceDocuSkyPage(entry, panel);
      }
    }
    return;
  }

  if (retryBtn) retryBtn.classList.add("is-hidden");

  if (cont.stoppedRepeated) {
    if (advanceBtn) advanceBtn.classList.add("is-hidden");
    setContStatus(t("error.page_repeated"), true);
  } else if (atLimit) {
    if (advanceBtn) advanceBtn.classList.add("is-hidden");
    setContStatus(t("continuation.page_limit", { max: fmt(cont.max_pages || 5) }), false);
  } else if (atEnd) {
    if (advanceBtn) advanceBtn.classList.add("is-hidden");
    setContStatus(t("continuation.page_end", { total: fmt(cont.total || 0) }), false);
  } else {
    if (advanceBtn) {
      advanceBtn.classList.remove("is-hidden");
      advanceBtn.disabled = busy;
      setPanelControlText(panel, advanceBtn, t("continuation.page_next", { next: fmt(nextNum), max: fmt(cont.max_pages || 5) }));
      advanceBtn.title = t("continuation.page_next_hint", { max: fmt(cont.max_pages || 5) });
      advanceBtn.onclick = () => advanceDocuSkyPage(entry, panel);
    }
    setContStatus(t("continuation.page_paused", { next: fmt(nextNum), max: fmt(cont.max_pages || 5) }), false);
  }
}

async function advanceContinuation(entry, panel, state, { render, method, fetchNext, applyResponse }) {
  const run = typeof activeRun === "undefined" ? null : activeRun;
  if (!searchLifecycle.canResume(run, entry, searchVersion, lastAnswers, searchBusy || normBusy)) return;

  state.advancing = true;
  state.advanceError = null;
  run.finished = false;
  run.stopAck = "none";

  const token = trackPending(run);
  try {
    render(panel, entry);
    setStatusKey("results.searching");
    syncSearchButton();
    const gen = entry.request.generation ?? run.version;
    const apiObj = typeof api === "function" ? api() : null;
    if (!apiObj || typeof apiObj[method] !== "function") return;
    const res = await fetchNext(apiObj, gen);
    if (!searchLifecycle.accepts(run, activeRun, searchVersion)) return;
    applyResponse(res);
  } catch {
    if (!searchLifecycle.accepts(run, activeRun, searchVersion)) return;
    state.advanceError = "network";
  } finally {
    state.advancing = false;
    settlePending(run, token);
    if (activeRun === run && !run.cleared && lastAnswers.includes(entry) && panel.isConnected !== false) {
      try { render(panel, entry); } catch { run.presentationFailed = true; }
    }
  }
}

async function advanceDocuSkyPage(entry, panel) {
  const cont = entry.answer?.continuation;
  if (!cont || cont.mode !== "page" || !cont.has_more || cont.page >= cont.max_pages
    || cont.stoppedRepeated || cont.advancing || cont.pendingPage) return;
  return advanceContinuation(entry, panel, cont, {
    render: renderPageContinuation,
    method: "docusky_page",
    fetchNext: (apiObj, gen) => apiObj.docusky_page({
      ...entry.request,
      page: (cont.page || 1) + 1,
      snapshot_id: entry.answer.snapshot_id || "",
      generation: gen,
    }),
    applyResponse(res) {
      if (res && res.error) {
        cont.advanceError = res.error;
        if (res.error === "page_repeated") {
          cont.has_more = false;
          cont.stoppedRepeated = true;
        }
      } else if (res && res.continuation) {
        cont.pendingPage = res;
      } else {
        cont.advanceError = "source_internal";
      }
    },
  });
}

async function applyDocuSkyPage(entry, panel) {
  if (panel?.dataset.stopped || panel?.dataset.normalizationChanged || normBusy) return;
  const cont = entry.answer?.continuation;
  const pending = cont?.pendingPage;
  if (!cont || !pending || cont.applying) return;
  const apiObj = typeof api === "function" ? api() : null;
  if (apiObj && typeof apiObj.apply_docusky_page === "function"
    && entry.answer.snapshot_id && pending.page_token) {
    // The first call replaces the snapshot and drops the staged page token
    // (Api.apply_docusky_page); a second call made before it answers gets
    // bad_request, shown as an error over a page that was applied.
    // cont.applying holds the button disabled until the first call answers.
    const answer = entry.answer;
    let merged;
    cont.advanceError = null;
    const setApplying = value => {
      cont.applying = value;
      globalThis.syncNormalizationButtons?.();
    };
    setApplying(true);
    renderPageContinuation(panel, entry);
    try {
      merged = answer.pagination
        ? await apiObj.apply_docusky_page(answer.snapshot_id, pending.page_token, true)
        : await apiObj.apply_docusky_page(answer.snapshot_id, pending.page_token);
    } catch {
      setApplying(false);
      if (panel?.isConnected !== false && entry.answer === answer) {
        cont.advanceError = "source_internal";
        renderPageContinuation(panel, entry);
      }
      return;
    }
    setApplying(false);
    if (panel?.dataset.stopped || panel?.isConnected === false || entry.answer !== answer) return;
    if (merged && merged.error) {
      cont.advanceError = merged.error;
      if (merged.error === "page_repeated") {
        cont.pendingPage = null;
        cont.has_more = false;
        cont.stoppedRepeated = true;
      }
      renderPageContinuation(panel, entry);
      return;
    }
    if (merged && merged.continuation) {
      entry.answer = merged;
      renderPanel(panel, entry.source, entry.answer, entry.request);
      return;
    }
  }

  if (entry.answer.pagination) {
    cont.advanceError = "source_internal";
    renderPageContinuation(panel, entry);
    return;
  }

  const seen = new Set((cont.identities || []).map(String));
  const nextCont = pending.continuation || {};
  const incoming = (nextCont.identities || []).map(String);
  if (incoming.length > 0 && incoming.every(id => seen.has(id))) {
    cont.pendingPage = null;
    cont.advanceError = "page_repeated";
    cont.has_more = false;
    cont.stoppedRepeated = true;
    renderPageContinuation(panel, entry);
    return;
  }
  const addRows = (base, added) => [
    ...(base || []),
    ...(added || []).filter(r => !seen.size || !r.text_id || !seen.has(String(r.text_id))),
  ];
  const nextTotal = nextCont.total ?? cont.total ?? 0;
  const mergedCont = {
    mode: "page",
    page: nextCont.page ?? (cont.page + 1),
    page_size: nextCont.page_size ?? cont.page_size,
    records: (cont.records || 0) + (nextCont.records || 0),
    accepted: (cont.accepted || 0) + (nextCont.accepted || 0),
    excluded: (cont.excluded || 0) + (nextCont.excluded || 0),
    total: nextTotal,
    has_more: Boolean(nextCont.has_more),
    max_pages: nextCont.max_pages ?? cont.max_pages,
    identities: [...(cont.identities || []), ...incoming.filter(id => !seen.has(id))],
  };
  const nextSource = { ...(entry.answer.source || {}) };
  nextSource.total = mergedCont.total;
  nextSource.records = mergedCont.records;
  nextSource.accepted = mergedCont.accepted;
  nextSource.excluded = mergedCont.excluded;
  entry.answer = {
    ...entry.answer,
    likely: addRows(entry.answer.likely, pending.likely),
    less: addRows(entry.answer.less, pending.less),
    source: nextSource,
    continuation: mergedCont,
  };
  renderPanel(panel, entry.source, entry.answer, entry.request);
}
function failValidation(field, key, vars) {
  terminalStatusKey = "";
  const message = t(key, vars);
  const bar = document.getElementById("results-bar");
  const wasHidden = Boolean(bar?.classList?.contains("is-hidden"));
  bar?.classList?.remove("is-hidden");
  const status = document.getElementById("status");
  status.classList?.add("is-error");
  if (typeof setLiveStatusText === "function") {
    setLiveStatusText(status, message, { reannounce: true, defer: wasHidden });
  } else {
    status.textContent = message;
  }
  document.getElementById("search-validation-detail").textContent = message;
  globalThis.workspaceUI?.reveal(field);
  setSearchFieldInvalid(field, true);
  field?.focus?.();
}

form.addEventListener("submit", async event => {
  // Validate the active controls here so hidden inputs cannot block submission.
  event.preventDefault();
  if (searchBusy || normBusy) return;
  clearSearchValidation();
  if (typeof setExportStatus === "function") setExportStatus("", null);
  if (!hasUsableSources()) {
    // The reason belongs to this submit, so it is shown only here; the Sources
    // view itself stays free of search errors during normal navigation.
    showSourceChoiceReason();
    showView("sources");
    return;
  }
  const currentMode = mode();
  let patternExpr = "";
  if (currentMode === "pattern") {
    if (!patternFile) {
      const built = buildPatternExpression();
      if (built.errorKey) {
        failValidation(built.field, built.errorKey, built.errorVars);
        return;
      }
      patternExpr = built.expression;
    }
  } else {
    const fields = currentMode === "pair" ? ["first", "second"] : ["query"];
    const missing = fields.find(id => !document.getElementById(id).value.trim());
    if (missing) {
      failValidation(document.getElementById(missing), "error.empty");
      return;
    }
  }
  const version = ++searchVersion;
  let run = null;
  try {
    const body = currentMode === "pair"
      ? { mode: "pair", first: document.getElementById("first").value, second: document.getElementById("second").value }
      : currentMode === "pattern"
        ? (patternFile
            ? { mode: "pattern", pattern_token: patternFile.token, pattern_file_name: patternFile.name }
            : { mode: "pattern", expression: patternExpr })
        : { mode: "words", query: document.getElementById("query").value };
    const names = sources();
    if (typeof reviewUI !== "undefined") reviewUI.capture(body, names, version);
    makePanels(names);
    lastAnswers = names.map(source => {
      const extra = source === "historydb"
        ? { site: historydbSite }
        : source === "nahf"
          ? { item: nahfItem }
          : source === "ships"
            ? { database: shipsDatabase }
            : source === "kyudb"
              ? { collection: kyudbCollection }
              : source === "sinoryukyu"
                ? { collection: sinoryukyuCollection }
                : source === "ryuoki"
                  ? { collection: ryuokiCollection }
                  : source === "sinicacorp"
                    ? { collection: sinicacorpCollection }
                    : source === "cbeta"
                      ? { sort: globalSortOrder() }
                      : {};
      return { source, answer: null, request: { ...body, ...extra, source, generation: version } };
    });
    run = beginSearchRun(version, lastAnswers);
    globalThis.workspaceUI?.begin(run);
    setStatusKey("");
    renderAll();
    updateSelectionNotice();
    document.getElementById("results-bar").classList.remove("is-hidden");
    syncSearchButton();
    // Each source answers on its own; a slow one does not hold back the others.
    // A panel rendering failure must not release the guard while another source
    // still has a request in flight.
    // Register every pending token before any bridge call starts so a synchronous
    // bridge throw cannot strand the guard with untracked work.
    const tokens = lastAnswers.map(() => trackPending(run));
    const tasks = lastAnswers.map((entry, index) =>
      receiveSource(run, entry, index, tokens[index]));
    await Promise.allSettled(tasks);
  } catch (error) {
    if (run) run.presentationFailed = true;
    if (run && run.pending.size === 0) maybeFinishRun(run);
    throw error;
  }
});

form.querySelectorAll("input[name=mode]").forEach(r => r.addEventListener("change", () => {
  clearSearchValidation();
  updateHint();
}));
document.getElementById("pattern-scope")?.addEventListener("change", () => {
  syncPatternScopeWindow();
  if (patternFile) clearPatternFileState();
});
document.getElementById("pattern-add-step")?.addEventListener("click", () => {
  addPatternStep();
  if (patternFile) clearPatternFileState();
});
document.getElementById("pattern-toggle-exclusions")?.addEventListener("click", event => {
  const box = document.getElementById("pattern-exclusions");
  if (!box) return;
  const open = box.classList.contains("is-hidden");
  box.classList.toggle("is-hidden", !open);
  event.currentTarget.setAttribute("aria-expanded", String(open));
  // Rebuilding here would detach the invalid field that validation is about to focus.
  if (open) box.querySelector("input")?.focus();
});
document.getElementById("pattern-exclusions")?.addEventListener("input", syncPatternExclusionCount);
form.addEventListener("input", event => {
  setSearchFieldInvalid(event.target, false);
});
const clearPatternFileOnInput = () => {
  if (patternFile) clearPatternFileState();
};
document.querySelector("#view-search .boxes.pattern")?.addEventListener("input", clearPatternFileOnInput);
document.getElementById("pattern-advanced")?.addEventListener("input", clearPatternFileOnInput);
let patternPickSeq = 0;
document.getElementById("pattern-file-pick")?.addEventListener("click", async () => {
  if (searchBusy) return;
  const seq = ++patternPickSeq;
  let res;
  try {
    res = await api().pick_pattern_file?.(t("search.pattern.filetype"));
  } catch {
    res = { error: "network" };
  }
  if (seq !== patternPickSeq || searchBusy) return;
  if (!res || res.cancelled) return;
  if (res.error) {
    terminalStatusKey = "";
    const bar = document.getElementById("results-bar");
    const wasHidden = Boolean(bar?.classList?.contains("is-hidden"));
    const status = document.getElementById("status");
    status.classList.add("is-error");
    if (typeof setLiveStatusText === "function") {
      setLiveStatusText(status, errorText(res.error, res), { reannounce: true, defer: wasHidden });
    } else {
      status.textContent = errorText(res.error, res);
    }
    bar.classList.remove("is-hidden");
    syncResultsBar();
    return;
  }
  document.querySelectorAll("#pattern-builder-steps .pattern-step").forEach((step, index) => {
    const termEl = step.querySelector(".pattern-term-input");
    const minEl = step.querySelector(".pattern-gap-min");
    const maxEl = step.querySelector(".pattern-gap-max");
    if (termEl) termEl.value = "";
    if (minEl) minEl.value = index === 0 ? "1" : "";
    if (maxEl) maxEl.value = index === 0 ? "20" : "";
  });
  document.querySelectorAll("#pattern-exclusions .pattern-exclusion-input")
    .forEach(input => { input.value = ""; });
  clearSearchValidation();
  syncPatternExclusionCount();
  patternFile = { token: res.token, name: res.name, count: res.count };
  syncPatternFile();
});
document.getElementById("pattern-file-clear")?.addEventListener("click", () => {
  clearPatternFileState();
  const folded = document.getElementById("pattern-library")?.hidden;
  document.getElementById(folded ? "pattern-library-toggle" : "pattern-file-pick")?.focus();
});
document.getElementById("export-results")?.addEventListener("click", async () => {
  if (searchBusy || exportBusy) return;
  const panels = exportablePanels();
  if (!panels.length) {
    setExportStatus(errorText("export_empty"), { type: "error", code: "export_empty", isError: true });
    return;
  }
  const fmt = document.getElementById("export-format")?.value || "csv";
  const sort = document.getElementById("sort")?.value || "source";
  await exportSnapshots({ panels, format: fmt, sort });
});

async function writePreparedExport(bridge, write, token, options) {
  let pending = token;
  let overwrite = "";
  try {
    const answer = await write.call(bridge, pending, "");
    pending = "";
    if (answer?.error !== "export_exists" || !answer.overwrite_token) {
      return answer || { error: "export_failed" };
    }
    overwrite = answer.overwrite_token;
    // Nothing is being written while the question is open.
    options?.report?.("");
    if (!await askExportOverwrite(answer.path, options)) return { cancelled: true };
    options?.report?.("export.working");
    const confirmed = await write.call(bridge, "", overwrite);
    overwrite = "";
    return confirmed || { error: "export_failed" };
  } finally {
    // Closing or failing to open the prompt must release the pending snapshot.
    if (pending || overwrite) {
      try { await bridge.cancel_export?.(pending, overwrite); } catch {}
    }
  }
}

async function exportSnapshots(request, report = setExportStatus) {
  if (searchBusy || exportBusy) return;
  exportBusy = true;
  syncResultsBar();
  report(t("export.working"), { type: "key", key: "export.working", isError: false });
  try {
    const filetypeKey = request.format === "jsonl" ? "export.filetype.jsonl" : "export.filetype.csv";
    const bridge = api();
    const prep = await bridge.pick_export_path(request, t(filetypeKey));
    if (!prep || prep.cancelled) {
      report(t("export.cancelled"), { type: "key", key: "export.cancelled", isError: false });
      return;
    }
    if (prep.error) {
      report(errorText(prep.error, prep), { type: "error", code: prep.error, payload: prep, isError: true });
      return;
    }
    const res = await writePreparedExport(bridge, bridge.export_results, prep.token, {
      withMetadata: true,
      report: key => report(key ? t(key) : "", key ? { type: "key", key, isError: false } : null),
    });
    if (res.cancelled) {
      report(t("export.cancelled"), { type: "key", key: "export.cancelled", isError: false });
      return;
    }
    if (res.error) {
      const code = res.error;
      report(errorText(code, res), { type: "error", code, payload: res, isError: true });
      return;
    }
    const done = {
      type: "key", key: "export.done", vars: { rows: res.rows, panels: res.panels, path: res.path },
      count: res.rows, isError: false,
    };
    report(exportStatusText(done), done);
  } catch {
    report(errorText("export_failed"), { type: "error", code: "export_failed", isError: true });
  } finally {
    exportBusy = false;
    syncResultsBar();
  }
}
// Hovering plays the arrows' dash; leaving with the mouse without pressing plays it in reverse so the arrows
// visibly go back (style.css ".swap.is-returning"). The class is cleared on re-entry, otherwise it would
// override the hover dash, and it is re-added after a reflow so leaving again mid-return restarts the return.
const swapButton = document.getElementById("swap");
const swapMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
let swapPressed = false;
swapButton.addEventListener("pointerenter", () => {
  swapPressed = false;
  swapButton.classList.remove("is-returning");
});
swapButton.addEventListener("pointerleave", event => {
  if (event.pointerType !== "mouse" || swapPressed || swapMotion.matches) return;
  swapButton.classList.remove("is-returning");
  void swapButton.offsetWidth;
  swapButton.classList.add("is-returning");
});
swapButton.addEventListener("animationend", event => {
  if (event.target.classList.contains("swap-arrow-bottom")) swapButton.classList.remove("is-returning");
});
swapButton.addEventListener("click", () => {
  swapPressed = true;
  const a = document.getElementById("first");
  const b = document.getElementById("second");
  [a.value, b.value] = [b.value, a.value];
});
document.querySelectorAll(".clear").forEach(button => button.addEventListener("click", () => {
  clearSearchInput(button.previousElementSibling);
}));

let normSettingsState = null;
let patternPresetsState = [];
let patternPresetBusy = false;

function setInlineStatus(el, text, isError = false) {
  if (!el) return;
  const value = text || "";
  if (typeof setLiveStatusText === "function") {
    setLiveStatusText(el, value, { reannounce: Boolean(value) });
  } else {
    el.textContent = value;
  }
  el.classList.toggle("is-error", Boolean(isError && value));
}

// Transfer focus before hiding the active control. An asynchronous response
// must leave focus where the user moved it in the meantime.
function handoffControlFocus(target, ...from) {
  if (from.includes(document.activeElement)) target?.focus?.({ preventScroll: true });
}

function setPendingControl(control, pending) {
  if (pending) control?.setAttribute("aria-disabled", "true");
  else control?.removeAttribute?.("aria-disabled");
}

const normFields = [
  ["variation_selectors", "norm-variation-selectors", "keep"],
  ["whitespace", "norm-whitespace", "keep"],
  ["line_breaks", "norm-line-breaks", "delete"],
  ["notes", "norm-notes", "barrier"],
  ["note_open", "norm-note-open", ""],
  ["note_close", "norm-note-close", ""],
];
let normVariantDraft = null;
let normFeedback = null;

function normalizationValues() {
  return Object.fromEntries(normFields.map(([key, id, fallback]) =>
    [key, document.getElementById(id)?.value ?? fallback]));
}

function showNormalizationFeedback(key = "", error = false) {
  normFeedback = key ? { key, error } : null;
  const status = document.getElementById("norm-status");
  setInlineStatus(status, key ? t(key) : "", error);
}

function normalizationDraft() {
  const values = normalizationValues();
  const enabled = Boolean(document.getElementById("norm-variants-enabled")?.checked);
  const active = normSettingsState?.variant_table;
  const table = enabled ? normVariantDraft?.variant_table || active : null;
  const dirty = enabled !== Boolean(active) || Boolean(normVariantDraft)
    || normFields.some(([key, , fallback]) => values[key] !== (normSettingsState?.[key] ?? fallback));
  return { values, enabled, table, dirty };
}

function syncNormalizationLabels() {
  const byId = id => document.getElementById(id);
  const name = byId("norm-variants-name");
  if (!name) return;
  const { enabled, table, dirty } = normalizationDraft();
  const pick = byId("norm-variants-pick");
  const discard = byId("norm-discard");
  byId("norm-pending").hidden = !dirty;
  if (!dirty) handoffControlFocus(byId("norm-apply"), discard);
  discard.hidden = !dirty;
  pick.hidden = !enabled;
  pick.classList.toggle("go", enabled && !table);
  pick.classList.toggle("open", !enabled || Boolean(table));
  pick.textContent = t(table ? "norm.variants_change" : "norm.variants_pick");
  if (table) {
    const label = t("norm.variants_active", {
      id: table.id, version: table.version, count: numberText(table.count),
    }, table.count);
    name.textContent = table.name ? [table.name, label].join(" · ") : label;
  } else {
    name.textContent = enabled ? t("norm.variants_none")
      : normSettingsState?.variant_table ? t("norm.variants_clear") : "";
  }
  name.hidden = !name.textContent;
  if (normFeedback) {
    const status = byId("norm-status");
    const text = t(normFeedback.key);
    if (status.textContent !== text) setInlineStatus(status, text, normFeedback.error);
  }
  syncNormalizationButtons();
}

function fillNormalizationFields(settings) {
  for (const [key, id, fallback] of normFields) {
    const field = document.getElementById(id);
    if (field) field.value = settings[key] ?? fallback;
  }
  document.getElementById("norm-variants-enabled").checked = Boolean(settings.variant_table);
}

function applyNormalizationUIState(settings) {
  if (!settings) return;
  normSettingsState = settings;
  normVariantDraft = null;
  fillNormalizationFields(settings);
  showNormalizationFeedback(settings.variants_missing ? "norm.variants_missing" : "", settings.variants_missing);
  syncNormalizationLabels();
}

function normalizationBlocked() {
  return searchLifecycle.normalizationBlocked(normBusy, searchBusy, isLocalBusy(), lastAnswers);
}

function syncNormalizationButtons() {
  const blocked = normalizationBlocked();
  const toggle = document.getElementById("norm-variants-enabled");
  const missing = toggle?.checked && !(normVariantDraft?.variant_table || normSettingsState?.variant_table);
  for (const id of ["norm-apply", "norm-reset", "norm-variants-pick", "norm-discard"]) {
    setPendingControl(document.getElementById(id), blocked || (id === "norm-apply" && missing));
  }
  // Editing during the rebuild would lose changes when the response fills the form.
  for (const [, id] of normFields) {
    const field = document.getElementById(id);
    if (field) field.disabled = normBusy;
  }
  if (toggle) toggle.disabled = normBusy;
}

function commitNormalizationResponse(res) {
  if (res.library) library = res.library;
  if (res.local) localState = res.local;
  if (res.settings) applyNormalizationUIState(res.settings);
  searchVersion = searchLifecycle.applyNormalization(activeRun, searchVersion, res);
  if (activeRun?.normalizationChanged) {
    document.querySelectorAll("#panels > .panel").forEach((panel, index) => {
      panel.dataset.normalizationChanged = "true";
      const entry = lastAnswers[index];
      if (entry?.answer?.session) renderSessionContinuation(panel, entry);
      if (entry?.answer?.continuation) renderPageContinuation(panel, entry);
    });
    setStatusKey("results.normalization_changed", { preserveExternal: true });
  }
  showLibrary();
  updateSource();
  showNormalizationFeedback("norm.saved");
}

async function runNormalizationAction(action, onSuccess) {
  if (normalizationBlocked()) return;
  normBusy = true;
  try {
    syncSearchButton();
    const res = await action();
    if (res?.cancelled) return;
    if (!res || res.error) {
      showNormalizationFeedback("error." + (res?.error || "normalization_conflict"), true);
      return;
    }
    onSuccess(res);
  } catch {
    showNormalizationFeedback("error.network", true);
  } finally {
    normBusy = false;
    syncSearchButton();
  }
}

async function submitNormalizationForm() {
  if (normalizationBlocked()) return;
  const { values, enabled, table } = normalizationDraft();
  if (enabled && !table) {
    document.getElementById("norm-variants-pick").focus();
    return;
  }
  if (enabled && normVariantDraft) values.variant_token = normVariantDraft.variant_token;
  if (!enabled && (normSettingsState?.variant_table || normVariantDraft || normSettingsState?.variants_missing)) {
    values.clear_variants = true;
  }
  await runNormalizationAction(() => api().update_normalization_settings(values), commitNormalizationResponse);
}

function editNormalization() {
  showNormalizationFeedback();
  syncNormalizationLabels();
}

function renderPatternPresets() {
  const select = document.getElementById("pattern-preset-select");
  if (!select) return;
  const previous = select.value;
  const opts = [];
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = t("search.pattern.preset_placeholder");
  opts.push(placeholder);
  for (const preset of patternPresetsState) {
    const opt = document.createElement("option");
    opt.value = preset.id;
    opt.textContent = preset.name;
    opts.push(opt);
  }
  select.replaceChildren(...opts);
  if (previous && patternPresetsState.some(p => p.id === previous)) {
    select.value = previous;
  } else {
    select.value = "";
  }
  syncPatternPresetButtons();
}

function syncPatternPresetButtons() {
  const select = document.getElementById("pattern-preset-select");
  const selected = Boolean(select?.value);
  const loadBtn = document.getElementById("pattern-preset-load");
  const delBtn = document.getElementById("pattern-preset-delete");
  const saveToggle = document.getElementById("pattern-preset-save-toggle");
  const saveConfirm = document.getElementById("pattern-preset-save-confirm");
  const presets = document.getElementById("pattern-presets-bar");
  const hasPresets = patternPresetsState.length > 0;
  if (!hasPresets) handoffControlFocus(document.getElementById("pattern-library-toggle"), select, loadBtn, delBtn);
  else if (!selected) handoffControlFocus(select, loadBtn, delBtn);
  if (presets) presets.hidden = !hasPresets;
  const pending = patternPresetBusy || searchBusy;
  for (const control of [loadBtn, delBtn]) {
    if (control) {
      control.hidden = !selected;
      control.disabled = !selected;
    }
    setPendingControl(control, selected && pending);
  }
  setPendingControl(saveToggle, pending);
  setPendingControl(saveConfirm, pending);
}

function showPresetSaveRow(show) {
  const row = document.getElementById("pattern-preset-save-row");
  if (!row) return;
  const toggle = document.getElementById("pattern-preset-save-toggle");
  const name = document.getElementById("pattern-preset-name");
  if (!show) {
    handoffControlFocus(toggle, name, document.getElementById("pattern-preset-save-confirm"),
      document.getElementById("pattern-preset-save-cancel"));
  }
  row.classList.toggle("is-hidden", !show);
  toggle?.setAttribute("aria-expanded", String(show));
  if (show) name?.focus();
}

function captureCurrentPatternBuilder() {
  const stepsEl = document.getElementById("pattern-builder-steps");
  if (!stepsEl) return { steps: [], scope: "sentence", window: "" };
  const exclByStepId = new Map();
  if (typeof document.querySelectorAll === "function") {
    document.querySelectorAll("#pattern-exclusions .pattern-exclusion-input").forEach(input => {
      if (input.dataset?.stepId) exclByStepId.set(input.dataset.stepId, input);
    });
  }
  const steps = [...stepsEl.querySelectorAll(".pattern-step")].map((step, index) => {
    const stepId = step.dataset?.stepId || "";
    const exclEl = (stepId && exclByStepId.get(stepId)) || document.getElementById(`pattern-exclusion-${index}`);
    return {
      term: step.querySelector(".pattern-term-input")?.value || "",
      min: step.querySelector(".pattern-gap-min")?.value || "",
      max: step.querySelector(".pattern-gap-max")?.value || "",
      exclusion: exclEl?.value || "",
    };
  });
  return {
    steps,
    scope: document.getElementById("pattern-scope")?.value || "sentence",
    window: document.getElementById("pattern-window")?.value || "",
  };
}

// Rebuild the pattern form from a captured builder. Presets and saved searches
// both restore through here, so a field added to captureCurrentPatternBuilder
// has one place to be read back.
function fillPatternBuilder(builder) {
  const stepsEl = document.getElementById("pattern-builder-steps");
  const exclusionsEl = document.getElementById("pattern-exclusions");
  if (!stepsEl) return false;
  stepsEl.replaceChildren();
  exclusionsEl?.replaceChildren();
  for (const [index, entry] of (builder?.steps || []).entries()) {
    const step = addPatternStep({ focus: false });
    if (!step) continue;
    const termIn = step.querySelector(".pattern-term-input");
    const minIn = step.querySelector(".pattern-gap-min");
    const maxIn = step.querySelector(".pattern-gap-max");
    if (termIn) termIn.value = entry.term || "";
    if (minIn) minIn.value = entry.min || "";
    if (maxIn) maxIn.value = entry.max || "";
    const stepId = step.dataset?.stepId || "";
    const exclInput = (stepId && exclusionsEl
      ? [...exclusionsEl.querySelectorAll(".pattern-exclusion-input")].find(el => el.dataset?.stepId === stepId)
      : null) || document.getElementById(`pattern-exclusion-${index}`);
    if (exclInput) exclInput.value = entry.exclusion || "";
  }
  syncPatternExclusionCount();
  const scopeEl = document.getElementById("pattern-scope");
  const winEl = document.getElementById("pattern-window");
  if (scopeEl) scopeEl.value = builder?.scope || "sentence";
  if (winEl) winEl.value = builder?.window ?? "";
  syncPatternScopeWindow();
  return true;
}

function applyPatternPreset(preset) {
  if (!preset?.builder?.steps?.length || !fillPatternBuilder(preset.builder)) return false;
  if (patternFile) clearPatternFileState();
  return true;
}

async function savePatternPresetFromForm() {
  if (patternPresetBusy || searchBusy) return;
  const bridge = api();
  if (typeof bridge.save_pattern_preset !== "function") return;
  const statusEl = document.getElementById("pattern-preset-status");
  const nameInput = document.getElementById("pattern-preset-name");
  const name = (nameInput?.value || "").trim();
  if (!name) {
    setInlineStatus(statusEl, t("search.pattern.preset_empty"), true);
    nameInput?.focus?.();
    return;
  }
  const built = buildPatternExpression();
  if (!built || built.errorKey || !built.expression) {
    if (built?.field) {
      clearSearchValidation();
      setInlineStatus(statusEl, "", false);
      failValidation(built.field, built.errorKey, built.errorVars);
    } else {
      setInlineStatus(statusEl, t(built?.errorKey || "error.bad_preset"), true);
    }
    return;
  }
  patternPresetBusy = true;
  syncPatternPresetButtons();
  try {
    const res = await bridge.save_pattern_preset({
      name,
      expression: built.expression,
      builder: captureCurrentPatternBuilder(),
    });
    if (!res || res.error) {
      setInlineStatus(statusEl, errorText(res?.error || "bad_preset", res), true);
      return;
    }
    patternPresetsState = Array.isArray(res.presets) ? res.presets : [];
    renderPatternPresets();
    if (res.preset?.id && document.getElementById("pattern-preset-select")) {
      document.getElementById("pattern-preset-select").value = res.preset.id;
      syncPatternPresetButtons();
    }
    showPresetSaveRow(false);
    if (nameInput) nameInput.value = "";
    setInlineStatus(statusEl, t("search.pattern.preset_saved", { name }), false);
  } catch {
    setInlineStatus(statusEl, errorText("bad_preset"), true);
  } finally {
    patternPresetBusy = false;
    syncPatternPresetButtons();
  }
}

for (const [, id] of normFields) {
  const field = document.getElementById(id);
  field?.addEventListener(field.tagName === "SELECT" ? "change" : "input", editNormalization);
}
document.getElementById("norm-variants-enabled")?.addEventListener("change", editNormalization);
document.getElementById("norm-apply")?.addEventListener("click", submitNormalizationForm);
document.getElementById("norm-reset")?.addEventListener("click", () => {
  if (normalizationBlocked()) return;
  fillNormalizationFields({});
  editNormalization();
});
document.getElementById("norm-discard")?.addEventListener("click", () => {
  if (normalizationBlocked()) return;
  const token = normVariantDraft?.variant_token;
  applyNormalizationUIState(normSettingsState || {});
  if (token) api().discard_normalization_variants(token).catch(() => {});
});
document.getElementById("norm-variants-pick")?.addEventListener("click", () => {
  if (!document.getElementById("norm-variants-enabled").checked) return;
  return runNormalizationAction(
    () => api().pick_normalization_variants(t("review.compare_variant_filetype")),
    selection => {
      normVariantDraft = selection;
      editNormalization();
    }
  );
});
document.getElementById("pattern-preset-select")?.addEventListener("change", () => {
  syncPatternPresetButtons();
});
document.getElementById("pattern-preset-load")?.addEventListener("click", () => {
  if (patternPresetBusy || searchBusy) return;
  const select = document.getElementById("pattern-preset-select");
  const preset = patternPresetsState.find(item => item.id === select?.value);
  if (preset && applyPatternPreset(preset)) {
    setInlineStatus(
      document.getElementById("pattern-preset-status"),
      t("search.pattern.preset_loaded", { name: preset.name }),
      false
    );
  }
});
document.getElementById("pattern-preset-save-toggle")?.addEventListener("click", () => {
  if (patternPresetBusy || searchBusy) return;
  const row = document.getElementById("pattern-preset-save-row");
  if (row) showPresetSaveRow(row.classList.contains("is-hidden"));
});
document.getElementById("pattern-preset-save-cancel")?.addEventListener("click", () => {
  showPresetSaveRow(false);
});
document.getElementById("pattern-preset-save-row")?.addEventListener("keydown", event => {
  if (event.isComposing || event.keyCode === 229 || event.defaultPrevented) return;
  if (event.key === "Escape") {
    event.preventDefault();
    if (!event.repeat) showPresetSaveRow(false);
  } else if (event.key === "Enter" && event.target === document.getElementById("pattern-preset-name")) {
    event.preventDefault();
    if (!event.repeat) return savePatternPresetFromForm();
  }
});
document.getElementById("pattern-preset-save-confirm")?.addEventListener("click", () => savePatternPresetFromForm());
document.getElementById("pattern-preset-delete")?.addEventListener("click", async () => {
  if (patternPresetBusy || searchBusy) return;
  const bridge = api();
  const select = document.getElementById("pattern-preset-select");
  const id = select?.value;
  if (!id || typeof bridge.delete_pattern_preset !== "function") return;
  const preset = patternPresetsState.find(item => item.id === id);
  patternPresetBusy = true;
  syncPatternPresetButtons();
  try {
    const res = await bridge.delete_pattern_preset(id);
    if (!res || res.error) {
      setInlineStatus(
        document.getElementById("pattern-preset-status"),
        errorText(res?.error || "bad_preset", res),
        true
      );
      return;
    }
    patternPresetsState = Array.isArray(res.presets) ? res.presets : [];
    renderPatternPresets();
    setInlineStatus(
      document.getElementById("pattern-preset-status"),
      t("search.pattern.preset_deleted", { name: preset?.name || "" }),
      false
    );
  } catch {
    setInlineStatus(
      document.getElementById("pattern-preset-status"),
      errorText("bad_preset"),
      true
    );
  } finally {
    patternPresetBusy = false;
    syncPatternPresetButtons();
  }
});

async function loadNormalizationAndPresets() {
  const bridge = api();
  try {
    if (typeof bridge.normalization_settings === "function") {
      applyNormalizationUIState(await bridge.normalization_settings());
    }
    if (typeof bridge.pattern_presets === "function") {
      const res = await bridge.pattern_presets();
      patternPresetsState = Array.isArray(res?.presets) ? res.presets : [];
      renderPatternPresets();
    }
  } catch { /* Non-fatal enhancement load failure leaves controls at defaults. */ }
}

const DEFAULT_CONTEXT_RADIUS = 1200;
const STEP_CONTEXT_RADIUS = 2400;
const MAX_CONTEXT_RADIUS = 20000;
let activeContextState = null;
let localContextSeq = 0;

function clearLocalContextBody() {
  const ids = ["local-context-title", "local-context-meta", "local-context-before", "local-context-match", "local-context-after"];
  for (const id of ids) {
    const el = document.getElementById(id);
    if (el) el.textContent = "";
  }
  document.getElementById("local-context-more-before")?.classList.add("is-hidden");
  document.getElementById("local-context-more-after")?.classList.add("is-hidden");
}

function renderLocalContextView(data, state, { centerMatch = false } = {}) {
  const byId = id => document.getElementById(id);
  const titleEl = byId("local-context-title");
  if (titleEl) titleEl.textContent = data.title || data.text_id || "";
  const metaParts = [
    data.source_id ? (typeof sourceName === "function" ? sourceName(data.source_id) : data.source_id) : "",
    data.text_id || "",
    data.work_source || "",
    data.edition || "",
    t("context.range", {
      start: numberText((data.window_start || 0) + 1),
      end: numberText(data.window_end || 0),
      total: numberText(data.total_chars || 0),
    }),
  ].filter(Boolean);
  const metaEl = byId("local-context-meta");
  if (metaEl) metaEl.textContent = joinText(metaParts);

  const beforeEl = byId("local-context-before");
  const matchEl = byId("local-context-match");
  const afterEl = byId("local-context-after");
  if (beforeEl) beforeEl.textContent = data.before_text || "";
  if (matchEl) matchEl.textContent = data.match_text || "";
  if (afterEl) afterEl.textContent = data.after_text || "";

  const canExpandBefore = Boolean(data.has_more_before) && state.beforeChars < MAX_CONTEXT_RADIUS;
  const canExpandAfter = Boolean(data.has_more_after) && state.afterChars < MAX_CONTEXT_RADIUS;
  const beforeBtn = byId("local-context-more-before");
  const afterBtn = byId("local-context-more-after");
  if (beforeBtn) {
    if (!canExpandBefore) handoffControlFocus(byId("local-context-body"), beforeBtn);
    beforeBtn.classList.toggle("is-hidden", !canExpandBefore);
  }
  if (afterBtn) {
    if (!canExpandAfter) handoffControlFocus(byId("local-context-body"), afterBtn);
    afterBtn.classList.toggle("is-hidden", !canExpandAfter);
  }
  const hitCap = (data.has_more_before && state.beforeChars >= MAX_CONTEXT_RADIUS)
    || (data.has_more_after && state.afterChars >= MAX_CONTEXT_RADIUS);
  setInlineStatus(
    byId("local-context-status"),
    hitCap ? t("context.cap_reached", { max: numberText(MAX_CONTEXT_RADIUS) }) : "",
    false
  );
  if (centerMatch) matchEl?.scrollIntoView?.({ block: "center" });
}

async function fetchLocalContext(state, { centerMatch = false } = {}) {
  const bridge = api();
  if (state.loading || typeof bridge.read_local_context !== "function") return;
  state.loading = true;
  const seq = ++localContextSeq;
  const statusEl = document.getElementById("local-context-status");
  const beforeBtn = document.getElementById("local-context-more-before");
  const afterBtn = document.getElementById("local-context-more-after");
  setPendingControl(beforeBtn, true);
  setPendingControl(afterBtn, true);
  setInlineStatus(statusEl, t("sources.loading"), false);
  try {
    const res = await bridge.read_local_context({
      source_id: state.source_id,
      snapshot_id: state.snapshot_id,
      row_id: state.row_id,
      before_chars: state.beforeChars,
      after_chars: state.afterChars,
    });
    const dialog = document.getElementById("local-context-dialog");
    if (seq !== localContextSeq || !dialog?.open) return;
    if (!res || res.error) {
      setInlineStatus(statusEl, errorText(res?.error || "local_context_unavailable", res), true);
      return;
    }
    renderLocalContextView(res, state, { centerMatch });
  } catch {
    if (seq !== localContextSeq) return;
    setInlineStatus(statusEl, errorText("local_context_unavailable"), true);
  } finally {
    state.loading = false;
    if (seq === localContextSeq) {
      setPendingControl(beforeBtn, false);
      setPendingControl(afterBtn, false);
    }
  }
}

async function openLocalContext({ source_id, snapshot_id, row_id }) {
  const dialog = document.getElementById("local-context-dialog");
  if (!dialog) return;
  clearLocalContextBody();
  activeContextState = {
    source_id,
    snapshot_id,
    row_id,
    beforeChars: DEFAULT_CONTEXT_RADIUS,
    afterChars: DEFAULT_CONTEXT_RADIUS,
  };
  if (!dialog.open && typeof dialog.showModal === "function") {
    if (globalThis.openReadingPane?.()) dialog.show();
    else dialog.showModal();
  }
  await fetchLocalContext(activeContextState, { centerMatch: true });
}

document.getElementById("local-context-more-before")?.addEventListener("click", () => {
  if (!activeContextState || activeContextState.loading) return;
  activeContextState.beforeChars = Math.min(MAX_CONTEXT_RADIUS, activeContextState.beforeChars + STEP_CONTEXT_RADIUS);
  return fetchLocalContext(activeContextState);
});
document.getElementById("local-context-more-after")?.addEventListener("click", () => {
  if (!activeContextState || activeContextState.loading) return;
  activeContextState.afterChars = Math.min(MAX_CONTEXT_RADIUS, activeContextState.afterChars + STEP_CONTEXT_RADIUS);
  return fetchLocalContext(activeContextState);
});
document.getElementById("local-context-dialog")?.addEventListener("close", () => {
  localContextSeq += 1;
  activeContextState = null;
});

// A failed start leaves every label empty if the catalog never arrived, so the
// error card reuses the catalog when it exists and otherwise shows its keys.
function showStartupError() {
  const box = document.getElementById("startup-error");
  const text = document.getElementById("startup-error-text");
  const retry = document.getElementById("startup-retry");
  box.classList.remove("is-inactive");
  retry?.classList?.remove("is-hidden");
  translate(box);
  const message = t("error.start_failed");
  if (typeof setLiveStatusText === "function") setLiveStatusText(text, message, { reannounce: true });
  else if (text) text.textContent = message;
}
function hideStartupError() {
  const box = document.getElementById("startup-error");
  const text = document.getElementById("startup-error-text");
  const retry = document.getElementById("startup-retry");
  box.classList.add("is-inactive");
  retry?.classList?.add("is-hidden");
  if (typeof setLiveStatusText === "function") setLiveStatusText(text, "");
  else if (text) text.textContent = "";
}

function languageKeydown(event, code) {
  const keys = ["ArrowDown", "ArrowRight", "ArrowUp", "ArrowLeft", "Home", "End"];
  if (!keys.includes(event.key)) return;
  event.preventDefault();
  const index = languages.findIndex(item => item.code === code);
  if (index < 0) return;
  let next = index;
  if (event.key === "Home") next = 0;
  else if (event.key === "End") next = languages.length - 1;
  else if (event.key === "ArrowDown" || event.key === "ArrowRight") next = (index + 1) % languages.length;
  else next = (index - 1 + languages.length) % languages.length;
  if (next !== index) {
    const target = [...document.querySelectorAll("#language-list .language-row")].find(item => item.dataset.code === languages[next].code);
    document.querySelectorAll("#language-list .language-row").forEach(item => { item.tabIndex = item === target ? 0 : -1; });
    target?.focus();
  }
}
function languageRow(code, name) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "language-row";
  button.dataset.code = code;
  button.setAttribute("lang", code);
  button.setAttribute("role", "radio");
  button.setAttribute("aria-checked", String(code === currentLanguage));
  button.tabIndex = code === currentLanguage ? 0 : -1;
  const label = document.createElement("span");
  label.className = "language-label";
  label.textContent = name;
  const check = document.createElement("span");
  check.className = "language-check";
  check.setAttribute("aria-hidden", "true");
  check.textContent = code === currentLanguage ? "✓" : "";
  button.append(label, check);
  button.addEventListener("click", () => chooseLanguage(code));
  button.addEventListener("keydown", event => languageKeydown(event, code));
  return button;
}
function updateLanguageList() {
  const list = document.getElementById("language-list");
  if (!list || !languages.length) return;
  const existing = [...list.querySelectorAll(".language-row")];
  if (existing.length !== languages.length) {
    list.replaceChildren(...languages.map(({ code, name }) => languageRow(code, name)));
  }
  languages.forEach(({ code, name }) => {
    const button = [...list.querySelectorAll(".language-row")].find(item => item.dataset.code === code);
    if (!button) return;
    button.setAttribute("lang", code);
    button.setAttribute("aria-checked", String(code === currentLanguage));
    button.tabIndex = code === currentLanguage ? 0 : -1;
    const label = button.querySelector(".language-label");
    if (label) label.textContent = name;
    const check = button.querySelector(".language-check");
    if (check) check.textContent = code === currentLanguage ? "✓" : "";
  });
}
let languageSaveRequestId = 0;
let languageSaveQueue = Promise.resolve();
async function chooseLanguage(code) {
  if (code === currentLanguage) return;
  const status = document.getElementById("language-status");
  if (status) {
    status.textContent = "";
    status.classList.remove("is-error");
  }
  const saveReqId = ++languageSaveRequestId;
  try {
    const applied = await setLanguage(code);
    if (!applied || saveReqId !== languageSaveRequestId) return;
    hideStartupError();
    const button = [...document.querySelectorAll("#language-list .language-row")]
      .find(item => item.dataset.code === code);
    button?.focus();
    // Writes run one after another in the order the languages were applied,
    // so the last language shown is the last one written; parallel writes can
    // finish out of order and persist an earlier pick. Every applied pick is
    // written, not only the newest: a later pick whose catalog fails never
    // writes, and the language left on screen must still be the saved one.
    const write = languageSaveQueue.then(() => api().save_language(code));
    languageSaveQueue = write.catch(() => {});
    const saved = await write;
    if (saveReqId !== languageSaveRequestId) return;
    if (!saved) throw new Error("language preference could not be saved");
  } catch (error) {
    console.error(error);
    if (saveReqId === languageSaveRequestId) {
      if (status) {
        status.classList.add("is-error");
        status.textContent = t("error.network");
      } else {
        showStartupError();
      }
    }
  }
}
async function loadHomeIcon() {
  try {
    const icon = document.querySelector(".brand-icon");
    if (icon) icon.src = await api().home_icon();
  } catch (error) {
    // A decorative image must not prevent the catalog and text library loading.
    console.error(error);
  }
}
async function initialize() {
  const [available, saved] = await Promise.all([api().languages(), api().saved_language()]);
  languages = available;
  if (!languages.length) throw new Error("no interface language");
  const browser = navigator.language || "en";
  const guess = languages.find(l => browser.startsWith(l.code))?.code
    ?? (browser.startsWith("zh") ? (/TW|HK|Hant/.test(browser) ? "zh-Hant" : "zh-Hans") : "en");
  currentLanguage = saved && languages.some(l => l.code === saved) ? saved : guess;
  updateLanguageList();
  // Load the catalog first: a later failure can then word its error in the chosen
  // language instead of leaving every label empty.
  await setLanguage(currentLanguage);
  void restoreSort();
  void loadHomeIcon();
  if (typeof loadWorkFinder === "function") void loadWorkFinder();
  let reviewed = [];
  const [generation, loaded, locals, options, kyudbCatalog, ryuokiCatalog, sinicacorpCatalog] = await Promise.all([
    api().search_generation(),
    api().library(),
    api().local_libraries(),
    api().source_options(),
    api().kyudb_catalog(),
    typeof api().ryuoki_catalog === "function"
      ? api().ryuoki_catalog()
      : Promise.resolve({ default: "01", items: [{ id: "01" }, { id: "05" }] }),
    typeof api().sinicacorp_catalog === "function"
      ? api().sinicacorp_catalog()
      : Promise.resolve({ default: "akiwi", items: [{ id: "akiwi" }, { id: "dkiwi" }] }),
    typeof api().docusky_reviewed === "function"
      ? Promise.resolve(api().docusky_reviewed()).then(items => { reviewed = items || []; })
      : Promise.resolve(),
  ]);
  searchVersion = Math.max(searchVersion, generation);
  library = loaded;
  localState = locals;
  fillKyudbCollections(kyudbCatalog);
  fillRyuokiCollections(ryuokiCatalog);
  fillSinicacorpCollections(sinicacorpCatalog);
  applySourceOptions(options);
  if (typeof loadNormalizationAndPresets === "function") void loadNormalizationAndPresets();
  for (const db of reviewed) reviewedDocusky.add(db);
  restoreSources();
  showLibrary();
  updateSource();
  if (currentView === "sources") autoLoadSavedSlots();
  if (currentView === "import") refreshHistoryAvailability();
}

let starting = false;
async function start() {
  if (starting) return;
  starting = true;
  const retry = document.getElementById("startup-retry");
  retry.disabled = true;
  try {
    await initialize();
    hideStartupError();
  } catch (error) {
    console.error(error);
    showStartupError();
  } finally {
    starting = false;
    retry.disabled = false;
  }
}
document.getElementById("startup-retry").addEventListener("click", start);

// Fields in a dialog end where its footer ends only if the stylesheet knows the
// width that a scroll area keeps for its scrollbar. Scrollbars that overlay the
// content keep none, and the system can switch between the two at any time.
function syncDialogGutter() {
  const probe = document.createElement("div");
  probe.className = "dialog-scroll dialog-gutter-probe";
  document.body.append(probe);
  document.documentElement.style.setProperty("--dialog-gutter", `${probe.offsetWidth - probe.clientWidth}px`);
  probe.remove();
}
syncDialogGutter();
window.addEventListener("focus", syncDialogGutter);

// The bridge may be ready before or after this script runs.
if (window.pywebview && window.pywebview.api && window.pywebview.api.languages) start();
else window.addEventListener("pywebviewready", start, { once: true });
