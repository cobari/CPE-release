/* The review dialog owns selection and edits. The bridge owns saved data. */
const reviewUI = (() => {
  const byId = id => document.getElementById(id);
  const dialog = byId("review-dialog");
  const feedback = byId("review-feedback");
  const status = byId("review-status");
  const unsaved = byId("review-unsaved");
  const saveSearch = byId("review-save-search");
  const exportButton = byId("review-export");
  const compareButton = byId("review-compare");
  const compareDialog = byId("review-compare-dialog");
  const compareToolbar = byId("review-compare-toolbar");
  const compareOptions = byId("review-compare-options");
  const ignorePunctInput = byId("review-compare-ignore-punct");
  const variantsInput = byId("review-compare-variants");
  const pickVariantsBtn = byId("review-compare-pick-variants");
  const clearVariantsBtn = byId("review-compare-clear-variants");
  const variantNameEl = byId("review-compare-variant-name");
  const compareSummary = byId("review-compare-summary");
  const compareLegend = byId("review-compare-legend");
  const compareLegendVariant = byId("review-compare-legend-variant");
  const compareSitesSection = byId("review-compare-sites");
  const compareSitesHeading = byId("review-compare-sites-heading");
  const compareSitesNote = byId("review-compare-sites-note");
  const compareSitesWrap = byId("review-compare-sites-wrap");
  const pasteOpen = byId("paste-compare-open");
  const pasteDialog = byId("paste-compare-dialog");
  const pasteRun = byId("paste-compare-run");
  const pasteInputs = pasteDialog ? Array.from(pasteDialog.querySelectorAll(".paste-compare-text")) : [];
  const pasteSummary = byId("paste-compare-summary");
  const compareExportMd = byId("review-compare-export-md");
  const compareExportCsv = byId("review-compare-export-csv");
  const compareExportStatus = byId("review-compare-export-status");
  const pasteExportMd = byId("paste-compare-export-md");
  const pasteExportCsv = byId("paste-compare-export-csv");
  const pasteExportStatus = byId("paste-compare-export-status");
  const reopenSaved = byId("review-reopen-saved");
  const accept = byId("review-accept-change");
  const pager = byId("review-pager");
  const prevPage = byId("review-prev-page");
  const nextPage = byId("review-next-page");
  const pageInfo = byId("review-page-info");
  const filterQueryInput = byId("review-filter-query");
  const filterSourceSelect = byId("review-filter-source");
  const filterStatusSelect = byId("review-filter-status");
  const filterNotesCheck = byId("review-filter-notes");
  const filterClearBtn = byId("review-filter-clear");
  const filterSummaryEl = byId("review-filter-summary");
  const backupExportBtn = byId("review-backup-export");
  const backupImportBtn = byId("review-backup-import");
  const PAGE_SIZE = 50;
  const MAX_NOTE_CHARS = 20000;
  const QUERY_PAUSE_MS = 250;
  const choices = new Set();
  // Rebuilding or closing the notebook must preserve edits without changing
  // the saved records used for filtering, comparison, backup and export.
  const candidateDrafts = new Map();
  const answers = new WeakMap();
  const evidenceScopes = new Set(["structural_candidate", "literal_occurrence", "provider_reference"]);
  let candidates = [];
  let pageOffset = 0;
  let totalCandidates = 0;
  let unfilteredCandidates = 0;
  let availableFilterSources = [];
  let filterVersion = 0;
  let filterTimer = null;
  let draft = null;
  let changedSearch = "";
  // The ids and options of the comparison on screen (candidate or pasted; the
  // two dialogs share the options). They change only from a successful answer,
  // so the checkboxes and the next request read the same values. Assigning
  // them before the call leaves them holding a request that failed or that
  // run() dropped while another call was in flight. comparedIds is empty while
  // no candidate comparison is on screen (clearComparisonView).
  let comparedIds = [];
  let compareAvailable = false;
  let pasteAvailable = false;
  let compareIgnorePunct = false;
  let compareGroupVariants = false;
  let compareUserVariantLoaded = false;
  let busy = false;
  let idle = Promise.resolve();
  // The comparison call in flight and the dialog that shows it, or null.
  // Closing that dialog stops the call (stopComparison), and the call then
  // answers { cancelled: true } even if its result arrived first, so a dialog
  // the reader closed never fills with a result they gave up.
  let comparing = null;

  function setStatusText(el, nextText) {
    if (!el) return;
    const text = String(nextText ?? "");
    if (el.textContent !== text) el.textContent = text;
  }

  function syncPager() {
    if (!pager) return;
    const showPager = totalCandidates > PAGE_SIZE;
    const heading = byId("review-candidates-heading");
    if (!showPager) {
      if (document.activeElement === prevPage || document.activeElement === nextPage) {
        if (heading) heading.tabIndex = -1;
        keepFocus(heading, prevPage, nextPage);
      }
      pager.classList.toggle("is-hidden", true);
      setStatusText(pageInfo, "");
      return;
    }
    pager.classList.toggle("is-hidden", false);
    const start = totalCandidates ? pageOffset + 1 : 0;
    const end = Math.min(pageOffset + candidates.length, totalCandidates);
    setStatusText(pageInfo, t("review.page_range", {
      start: numberText(start), end: numberText(end), total: numberText(totalCandidates),
    }));
    const prevDisabled = pageOffset <= 0 || busy;
    const nextDisabled = pageOffset + candidates.length >= totalCandidates || busy;
    if (prevPage && prevDisabled && document.activeElement === prevPage) {
      if (!nextDisabled && nextPage) keepFocus(nextPage, prevPage);
      else {
        if (heading) heading.tabIndex = -1;
        keepFocus(heading, prevPage);
      }
    }
    if (nextPage && nextDisabled && document.activeElement === nextPage) {
      if (!prevDisabled && prevPage) keepFocus(prevPage, nextPage);
      else {
        if (heading) heading.tabIndex = -1;
        keepFocus(heading, nextPage);
      }
    }
    if (prevPage) prevPage.disabled = prevDisabled;
    if (nextPage) nextPage.disabled = nextDisabled;
  }

  function syncCollationExportButtons() {
    const blocked = busy || searchBusy || exportBusy;
    const canCandidate = compareAvailable && comparedIds.length >= 2 && !blocked;
    const canPaste = pasteAvailable && Array.isArray(pasteCompared) && pasteCompared.length >= 2 && !blocked;
    if (compareExportMd) compareExportMd.disabled = !canCandidate;
    if (compareExportCsv) compareExportCsv.disabled = !canCandidate;
    if (pasteExportMd) pasteExportMd.disabled = !canPaste;
    if (pasteExportCsv) pasteExportCsv.disabled = !canPaste;
  }

  function readFilters() {
    return {
      source: filterSourceSelect?.value || "",
      status: filterStatusSelect?.value || "",
      has_note: Boolean(filterNotesCheck?.checked),
      query: (filterQueryInput?.value || "").trim(),
    };
  }

  function hasActiveFilters(filters = readFilters()) {
    return Boolean(filters.source || filters.status || filters.has_note || filters.query);
  }

  function syncFiltersUI() {
    const active = hasActiveFilters();
    if (filterClearBtn) filterClearBtn.classList.toggle("is-hidden", !active);
    setStatusText(filterSummaryEl, active
      ? t("review.filter_count", {
          matched: numberText(totalCandidates),
          total: numberText(unfilteredCandidates),
        })
      : "");
    if (filterSourceSelect && typeof filterSourceSelect.replaceChildren === "function") {
      const current = filterSourceSelect.value || "";
      const allOpt = document.createElement("option");
      allOpt.value = "";
      allOpt.textContent = t("review.filter_all_sources");
      const seen = new Set(availableFilterSources);
      if (current) seen.add(current);
      const opts = [allOpt];
      for (const code of [...seen].sort()) {
        const opt = document.createElement("option");
        opt.value = code;
        opt.textContent = candidateSourceName(code);
        opts.push(opt);
      }
      filterSourceSelect.replaceChildren(...opts);
      filterSourceSelect.value = current;
    }
  }

  function resetFilters() {
    if (filterQueryInput) filterQueryInput.value = "";
    if (filterSourceSelect) filterSourceSelect.value = "";
    if (filterStatusSelect) filterStatusSelect.value = "";
    if (filterNotesCheck) filterNotesCheck.checked = false;
  }

  function sync() {
    saveSearch.disabled = !draft || searchBusy || busy;
    exportButton.disabled = !choices.size || busy || searchBusy || exportBusy;
    compareButton.disabled = choices.size < 2 || choices.size > 4 || busy || exportBusy;
    if (backupExportBtn) backupExportBtn.disabled = busy || exportBusy || searchBusy;
    if (backupImportBtn) backupImportBtn.disabled = busy || exportBusy || searchBusy;
    syncCollationExportButtons();
    syncFiltersUI();
    syncPager();
  }

  // A status line keeps the function that wrote it, so retranslate() can write
  // it again in a newly chosen language. Plain text (or "") clears it; a line
  // written only as text would keep the previous language after a switch.
  const messageRenderers = new Map();
  function message(target, value, isError = false) {
    const render = typeof value === "function" ? value : null;
    const next = render ? render() : value;
    if (typeof setLiveStatusText === "function") {
      setLiveStatusText(target, next, { reannounce: Boolean(next) });
    } else {
      target.textContent = next;
    }
    target.classList.toggle("is-error", isError);
    if (render) messageRenderers.set(target, render);
    else messageRenderers.delete(target);
  }

  function retranslate() {
    for (const [target, render] of messageRenderers) target.textContent = render();
  }

  // One bridge call at a time; a call made while another is in flight returns
  // null without running. A caller must not change state before run() answers.
  async function run(action, target = status, failure = "review_storage") {
    if (busy) return null;
    // A save can finish after its results disappear. Only the originating
    // search may report that save on the form, even for an identical query.
    const submitted = draft;
    const stale = () => target === feedback && submitted !== draft;
    busy = true;
    let settle;
    idle = new Promise(resolve => { settle = resolve; });
    sync();
    try {
      const answer = await action();
      if (stale()) return null;
      if (answer?.error) message(target, () => errorText(answer.error, answer), true);
      return answer;
    } catch {
      if (!stale()) message(target, () => errorText(failure), true);
      return null;
    } finally {
      busy = false;
      sync();
      settle();
    }
  }

  // run() for a comparison shown in dialogNode. summaryNode says the
  // comparison is running until the caller renders the answer.
  async function runComparison(dialogNode, summaryNode, call, target, failure) {
    if (busy) return null;
    const request = { dialog: dialogNode, cancelled: false };
    if (summaryNode) message(summaryNode, () => t("sources.loading"));
    return run(async () => {
      comparing = request;
      try {
        const answer = await call();
        return request.cancelled ? { cancelled: true } : answer;
      } catch (error) {
        if (request.cancelled) return { cancelled: true };
        throw error;
      } finally {
        comparing = null;
      }
    }, target, failure);
  }

  function stopComparison(dialogNode) {
    const request = comparing;
    if (!request || request.dialog !== dialogNode || request.cancelled) return;
    request.cancelled = true;
    const bridge = api();
    if (typeof bridge.cancel_comparison !== "function") return;
    // The stopped call's answer is dropped either way; a failed cancel only
    // means the bridge finishes that work before the next call can start.
    Promise.resolve().then(() => bridge.cancel_comparison()).catch(() => {});
  }

  // Resolves once no call started by run() is in flight, for an action that
  // must run rather than be dropped.
  async function whenIdle() {
    while (busy) await idle;
  }

  function element(tag, value = "") {
    const node = document.createElement(tag);
    node.textContent = value;
    return node;
  }

  // Disabling or replacing the focused control drops keyboard focus to the
  // page body, and the next Tab starts again from the top of the window. Focus
  // moves to target only while it is on one of `from` or was dropped, so an
  // element the user moved to during the call keeps it.
  function keepFocus(target, ...from) {
    const active = document.activeElement;
    if (active && active !== document.body && !from.includes(active)) return;
    target?.focus?.();
  }

  // After a list is rebuilt, the item now at index (or the last one) takes
  // focus; an empty list hands it to the list's heading. children is an
  // HTMLCollection in the webview, so it is only indexed here.
  function focusListPosition(listId, headingId, index, ...from) {
    const items = byId(listId)?.children || [];
    const item = items.length ? items[Math.max(0, Math.min(index, items.length - 1))] : null;
    let target = item?.querySelector?.("input, button") || null;
    if (!target) {
      target = byId(headingId);
      if (target) target.tabIndex = -1;
    }
    keepFocus(target, ...from);
  }

  // "Set as base" rebuilds the cards, removing the clicked button; the new
  // base card takes focus once the answer is on screen.
  function focusBaseCard(list) {
    const baseCard = list?.children[0];
    if (!baseCard) return;
    baseCard.tabIndex = -1;
    keepFocus(baseCard);
  }

  function button(key, action) {
    const node = element("button", t(key));
    node.type = "button";
    node.className = "link-button";
    node.addEventListener("click", action);
    return node;
  }

  // Each list item repeats the same controls. Without the item's name in the
  // accessible name, a screen reader's control list offers a column of
  // identical "Remove" entries. The visible text stays the short label, which
  // the accessible name still contains.
  // An item without a name keeps the label alone rather than ": Remove".
  function itemControl(node, item, label = node.textContent) {
    if (item) node.setAttribute("aria-label", t("review.item_action", { item, action: label }));
    return node;
  }

  function setSearchDraft(next) {
    draft = next;
    message(feedback, "");
  }

  function capture(query, sources, generation) {
    const builder = { steps: [], scope: "sentence", window: "" };
    if (query.mode === "pattern") {
      const exclByStepId = new Map();
      if (typeof document.querySelectorAll === "function") {
        document.querySelectorAll("#pattern-exclusions .pattern-exclusion-input").forEach(input => {
          if (input.dataset?.stepId) exclByStepId.set(input.dataset.stepId, input);
        });
      }
      builder.steps = [...document.querySelectorAll("#pattern-builder-steps .pattern-step")].map(
        (step, index) => {
          const stepId = step.dataset?.stepId || "";
          const exclEl = (stepId && exclByStepId.get(stepId)) || byId(`pattern-exclusion-${index}`);
          return {
            term: step.querySelector(".pattern-term-input").value,
            min: step.querySelector(".pattern-gap-min").value,
            max: step.querySelector(".pattern-gap-max").value,
            exclusion: exclEl?.value || "",
          };
        }
      );
      builder.scope = byId("pattern-scope").value;
      builder.window = byId("pattern-window").value;
    }
    setSearchDraft({
      query: { ...query }, sources: [...sources], builder, generation,
      sort: byId("sort").value,
      options: {
        historydb_site: historydbSite, historydb_item: historydbItem,
        nahf_item: nahfItem, ships_database: shipsDatabase,
        kyudb_collection: kyudbCollection,
      },
    });
  }

  // number is the position app.js card() shows on the card. Every card has
  // this button, so its accessible name carries that number and the card's
  // title (one work can give several cards with the same title); nothing
  // beyond what the card shows. The card is rebuilt, and so renamed, when the
  // language changes.
  function card(node, row, section, number) {
    const answer = section ? answers.get(section.closest(".panel")) : null;
    if (!answer) return;
    const session = answer.session;
    const pointer = answer.snapshot_id
      ? { snapshot_id: answer.snapshot_id }
      : session && { session_id: session.id, revision: session.displayedRevision ?? session.revision };
    const id = session ? row.result_id : row.id;
    if (!pointer || !id) return;
    const item = joinText([number === undefined ? "" : String(number), row.title || ""].filter(Boolean));
    const save = itemControl(button("review.save_candidate", async () => {
      save.disabled = true;
      const result = await run(() => api().save_review_candidate(pointer, id), feedback);
      if (result?.id) {
        save.textContent = t("review.saved");
        save.title = save.textContent;
        itemControl(save, item);
        message(feedback, () => t("review.saved"));
        // The button stays disabled and cannot hold focus; its card takes it.
        node.tabIndex = -1;
        keepFocus(node, save);
      } else {
        save.disabled = false;
        keepFocus(save, save);
      }
    }), item);
    save.classList.add("review-card-action");
    node.querySelector("header").append(save);
  }

  function queryLabel(query) {
    if (query.mode === "pair") return t("results.query_pair", query);
    return query.query || query.expression || query.pattern_file_name || query.pattern_file || "";
  }

  function setChangedSearch(id = "", options = null) {
    changedSearch = id;
    const showReopen = Boolean(id && options?.can_reopen);
    const showCurrent = Boolean(id && options?.has_current !== false);
    if (reopenSaved) reopenSaved.classList.toggle("is-hidden", !showReopen);
    accept.classList.toggle("is-hidden", !showCurrent);
  }

  async function restore(id, confirmed = false, mode = "auto") {
    if (searchBusy || isLocalBusy() || savingSources) {
      message(status, () => errorText("local_busy"), true);
      return;
    }
    // run() would drop this call; leave the prompt and status as they are.
    if (busy) return;
    setChangedSearch();
    message(status, () => t("sources.loading"));
    const result = await run(() => (
      confirmed || mode !== "auto"
        ? api().restore_review_search(id, Boolean(confirmed), mode)
        : api().restore_review_search(id, false)
    ));
    if (result?.error === "review_changed") {
      setChangedSearch(id, result);
      if (result.different_input) {
        message(status, () => errorText("review_different_input", result), true);
      }
      return;
    }
    if (!result || result.error) return;
    clearResults();
    clearPatternFileState();
    const query = result.query;
    form.querySelector(`input[name="mode"][value="${query.mode}"]`).checked = true;
    byId("first").value = query.first || "";
    byId("second").value = query.second || "";
    byId("query").value = query.query || "";
    if (query.mode === "pattern") {
      byId("pattern-builder-steps").replaceChildren();
      byId("pattern-exclusions").replaceChildren();
      for (const values of result.builder?.steps || []) {
        const step = addPatternStep();
        step.querySelector(".pattern-term-input").value = values.term || "";
        step.querySelector(".pattern-gap-min").value = values.min || "";
        step.querySelector(".pattern-gap-max").value = values.max || "";
        const index = byId("pattern-builder-steps").children.length - 1;
        const stepId = step.dataset?.stepId || "";
        const exclEl = (stepId && typeof document.querySelectorAll === "function"
          ? [...document.querySelectorAll("#pattern-exclusions .pattern-exclusion-input")]
            .find(input => input.dataset?.stepId === stepId)
          : null) || byId(`pattern-exclusion-${index}`);
        if (exclEl) exclEl.value = values.exclusion || "";
      }
      syncPatternExclusionCount();
      byId("pattern-scope").value = result.builder?.scope || "sentence";
      byId("pattern-window").value = result.builder?.window ?? "";
      syncPatternScopeWindow();
      patternFile = result.pattern_file;
      syncPatternFile();
    }
    library = result.library || library;
    if (result.normalization && typeof applyNormalizationUIState === "function") {
      applyNormalizationUIState(result.normalization);
    }
    localState = result.libraries;
    localState.selected = result.sources;
    applySourceOptions(result.options);
    if (result.sources.includes("docusky")) {
      docuskyBox.value = "docusky";
      docuskySelect.value = "docusky";
    }
    restoreSources();
    if (historydbCatalog.has(historydbSite)) fillHistorydbItems(historydbCatalog.get(historydbSite));
    if ([...nahfItemSelect.options].some(option => option.value === nahfItem)) {
      nahfItemSelect.value = nahfItem;
    }
    byId("sort").value = result.sort;
    showLibrary();
    updateHint();
    updateSource();
    dialog.close();
    showView("search");
    message(feedback, () => t("review.restored"));
  }

  function syncDraftNotice() {
    if (!unsaved || Boolean(unsaved.textContent) === Boolean(candidateDrafts.size)) return;
    message(unsaved, candidateDrafts.size ? () => t("review.unsaved_changes") : "");
  }

  function candidateItem(item) {
    const article = element("article");
    article.className = "review-item";
    const result = item.result;
    const label = element("label");
    const check = element("input");
    check.type = "checkbox";
    check.checked = choices.has(item.id);
    check.addEventListener("change", () => {
      if (check.checked) choices.add(item.id);
      else choices.delete(item.id);
      sync();
    });
    const name = result.title || result.text_id || item.source_id;
    label.append(check, element("strong", name));
    const input = candidateInput(item);
    const metadata = [candidateSourceName(item.source_id), input?.path, input?.source, queryLabel(item.query)];
    article.append(label, element("p", joinText(metadata.filter(Boolean))));
    if (/^https?:\/\//.test(result.link || "")) {
      article.append(itemControl(button("review.source", () => openSourceLink(result.link)), name));
    }
    if (!item.reference_only && result.segment) {
      const excerpt = element("p");
      excerpt.lang = "lzh";
      excerpt.append(marked(typeof displayParts === "function" ? displayParts(result).segment : result.segment));
      article.append(excerpt);
    }
    if (result.citation && typeof CITATION_FIELDS !== "undefined") {
      const parts = [];
      for (const [field, label] of CITATION_FIELDS) {
        if (result.citation[field]) parts.push(t(label, { value: result.citation[field] }));
      }
      if (parts.length) {
        const citation = element("p", joinText(parts));
        citation.className = "citation";
        article.append(citation);
      }
    }
    const field = element("label", t("review.note"));
    const note = element("textarea");
    const pending = candidateDrafts.get(item.id);
    // A textarea uses LF even when the saved note came from a CRLF backup.
    let savedNote = (item.note ?? "").replace(/\r\n?/g, "\n");
    note.value = pending?.note ?? savedNote;
    note.maxLength = MAX_NOTE_CHARS;
    note.rows = 2;
    itemControl(note, name, t("review.note"));
    field.append(note);
    const state = element("select");
    itemControl(state, name, t("review.state"));
    for (const value of ["unreviewed", "keep", "exclude"]) state.add(new Option(t(`review.${value}`), value));
    state.value = pending?.status ?? item.status;
    const discard = itemControl(button("review.discard_changes", () => {
      note.value = savedNote;
      state.value = item.status;
      note.focus();
      syncDraft();
    }), name);
    function syncDraft() {
      const changed = note.value !== savedNote || state.value !== item.status;
      if (changed) candidateDrafts.set(item.id, { note: note.value, status: state.value });
      else candidateDrafts.delete(item.id);
      article.classList.toggle("has-draft", changed);
      discard.classList.toggle("is-hidden", !changed);
      if (changed && status.textContent === t("review.saved")) message(status, "");
      syncDraftNotice();
    }
    note.addEventListener("input", syncDraft);
    state.addEventListener("change", syncDraft);
    syncDraft();
    const actions = element("div");
    actions.className = "review-item-actions";
    actions.append(state,
      itemControl(button("review.save_note", async () => {
        if (busy) return;
        const nextStatus = state.value;
        const nextNote = note.value;
        discard.disabled = true;
        const result = await run(() => api().update_review_candidate(item.id, nextStatus, nextNote));
        discard.disabled = false;
        if (result?.id) {
          item.status = nextStatus;
          item.note = nextNote;
          savedNote = nextNote;
          // The reader may have kept typing while the submitted values saved.
          syncDraft();
          if (!candidateDrafts.has(item.id)) message(status, () => t("review.saved"));
        }
      }), name),
      discard,
      itemControl(button("review.remove", () => remove(item.id, article, "review-candidates", "review-candidates-heading")), name)
    );
    article.append(field, actions);
    return article;
  }

  function comparisonCard(item) {
    const result = item.result;
    const input = candidateInput(item);
    const canonical = result.record?.schema === "cpe.result/1" || result.record?.schema === "cpe.occurrence/1";
    const record = !item.reference_only && canonical ? result.record : null;
    const span = record?.segment?.src;
    const position = Array.isArray(span) && span.length === 2 && span.every(Number.isInteger)
      ? positionLabel(span[0], span[1]) : "";
    const scope = evidenceScopes.has(result.evidence_scope) ? result.evidence_scope : "unknown";
    const missing = t("review.compare_not_recorded");
    const article = element("article");
    article.className = "review-item review-comparison-card";
    const name = result.title || result.text_id || item.source_id;
    article.append(element("h3", name));

    if (!item.reference_only && result.segment) {
      const excerpt = element("p");
      excerpt.className = "text review-comparison-excerpt";
      excerpt.lang = "lzh";
      const parts = typeof displayParts === "function" ? displayParts(result) : result;
      const labels = typeof omissionLabel === "function";
      if (labels && parts.omittedBefore) excerpt.append(omissionLabel("results.omitted_before"));
      for (const part of ["before", "segment", "after"]) {
        if (!parts[part]) continue;
        const text = element("span");
        text.className = part;
        text.append(marked(parts[part]));
        excerpt.append(text);
      }
      if (labels && parts.omittedAfter) excerpt.append(omissionLabel("results.omitted_after"));
      article.append(excerpt);
    } else {
      article.append(element("p", item.reference_only ? t("review.compare_reference_only") : missing));
    }

    if (result.citation && typeof CITATION_FIELDS !== "undefined") {
      const parts = [];
      for (const [field, label] of CITATION_FIELDS) {
        if (result.citation[field]) parts.push(t(label, { value: result.citation[field] }));
      }
      if (parts.length) {
        const citation = element("p", joinText(parts));
        citation.className = "citation";
        article.append(citation);
      }
    }

    const details = element("dl");
    const source = joinText([input?.path, input?.source].filter(Boolean)) || candidateSourceName(item.source_id);
    const fields = [
      ["review.compare_source", source],
      ["review.compare_edition", input?.edition || missing],
      ["review.compare_position", position || missing],
      ["review.compare_evidence", t(`review.evidence.${scope}`)],
    ];
    if (record?.grade) fields.push(["review.compare_grade", gradeLabel(record.grade)]);
    for (const [key, value] of fields) {
      details.append(element("dt", t(key)), element("dd", value));
    }
    article.append(details);
    const link = result.link || input?.source;
    if (/^https?:\/\//.test(link || "")) {
      article.append(itemControl(button("review.source", () => openSourceLink(link)), name));
    }
    return article;
  }

  // One slot can contain candidates saved from different folders over time.
  function candidateSourceName(code) {
    const index = LOCAL_SOURCES.indexOf(code);
    return index < 0 ? sourceName(code) : t("local.slot", { n: index + 1 });
  }

  function candidateInput(item) {
    if (item.reference_only || !LOCAL_SOURCES.includes(item.source_id)) return;
    // Pages contain a projection. Comparisons and older bridges return full records.
    if (!item.provenance) return item.saved_input;
    const inputs = item.provenance.inputs;
    const id = item.result.text_id;
    if (!Array.isArray(inputs) || typeof id !== "string" || !id.trim()) return;
    const matches = inputs.filter(entry => entry?.text_id === id);
    if (matches.length !== 1) return;
    const text = value => typeof value === "string" && value.trim() ? value : "";
    const { path, source, edition } = matches[0];
    return { path: text(path), source: text(source), edition: text(edition) };
  }

  // Positions count characters from 1 for readers; the saved spans are
  // zero-based and end-exclusive, and an empty span is a point between two
  // characters (an insertion site).
  function positionLabel(start, end) {
    const fmt = n => (typeof numberText === "function" ? numberText(n) : n);
    if (end > start + 1) return t("review.position_range", { start: fmt(start + 1), end: fmt(end) });
    if (end === start + 1) return t("review.position_char", { n: fmt(end) });
    return start === 0 ? t("review.position_start") : t("review.position_after", { n: fmt(start) });
  }

  // docs/spec/m0-spec.md sections 9.3 and 14.2 define these grades.
  const KNOWN_GRADES = new Set([
    "record_candidate", "snippet_pattern", "window_pattern", "sentence_pattern",
    "clause_pattern", "adjacent_fixed", "indeterminate",
  ]);

  // A grade the catalog does not name is shown as recorded rather than hidden.
  function gradeLabel(grade) {
    return KNOWN_GRADES.has(grade) ? t(`review.grade.${grade}`) : grade;
  }

  function searchItem(item) {
    const article = element("article");
    article.className = "review-item";
    const query = queryLabel(item.query);
    const target = item.sources.includes("kyudb") ? kyudbTarget(item.options?.kyudb_collection) : "";
    const name = target ? joinText([query, target]) : query;
    article.append(element("strong", query));
    article.append(element("p", joinText(item.sources.map(code => code === "kyudb" ? target : sourceName(code)))));
    article.append(
      itemControl(button("review.restore", () => restore(item.id)), name),
      itemControl(button("review.remove", () => remove(item.id, article, "review-searches", "review-searches-heading")), name)
    );
    return article;
  }

  const DIFF_STYLE = new Map([
    ["delete", ["del", "del"]],
    ["insert", ["ins", "ins"]],
    ["variant", ["mark", "var"]],
    ["ignored", ["span", "ign"]],
  ]);

  function diffNode(kind, value, legend) {
    const [tag, suffix] = DIFF_STYLE.get(kind) || ["span", "eq"];
    const node = element(tag, value || "");
    node.className = `diff-${suffix}`;
    if (suffix !== "eq") node.setAttribute("aria-describedby", `${legend}-${suffix}-label`);
    return node;
  }

  function applySegmentDiff(card, spans, legend = "review-compare-legend") {
    if (!Array.isArray(spans) || !card?.children) return;
    // Element.children is an HTMLCollection, which has no Array methods; calling
    // .find on it directly throws in the webview and aborts the whole comparison.
    const excerpt = Array.from(card.children).find(
      child => typeof child.className === "string" && child.className.split(/\s+/).includes("review-comparison-excerpt")
    );
    const segmentEl = excerpt?.children
      ? Array.from(excerpt.children).find(child => child.className === "segment")
      : undefined;
    if (!segmentEl) return;
    const nodes = spans.map(span => diffNode(span.kind, span.text, legend));
    segmentEl.replaceChildren(...nodes);
  }

  const CANDIDATE_NOTE_KEYS = {
    counts: "review.compare_witness_counts",
    countsVariants: "review.compare_witness_counts_variants",
    unavailable: "review.compare_witness_unavailable",
  };
  const PASTE_NOTE_KEYS = {
    counts: "paste.witness_counts",
    countsVariants: "paste.witness_counts_variants",
    unavailable: "paste.witness_empty",
  };

  function decorateComparisonCard(card, index, witnessInfo, onSetBase, keys = CANDIDATE_NOTE_KEYS) {
    const head = element("div");
    head.className = "review-compare-card-head";
    const badge = element(
      "span",
      index === 0 ? t("review.compare_slot_base", { n: 1 }) : t("review.compare_slot_witness", { n: index + 1 })
    );
    badge.className = index === 0 ? "review-compare-badge is-base" : "review-compare-badge";
    head.append(badge);
    if (index === 0) {
      card.className = `${card.className} is-base`.trim();
    } else if (typeof onSetBase === "function") {
      const setBaseBtn = itemControl(button("review.compare_set_base", () => onSetBase(index)), badge.textContent);
      setBaseBtn.classList.add("review-compare-set-base");
      head.append(setBaseBtn);
    }
    card.replaceChildren(head, ...card.children);

    if (index > 0 && witnessInfo) {
      const note = element("p");
      note.className = "review-compare-witness-note";
      if (!witnessInfo.available) {
        note.textContent = t(keys.unavailable);
      } else {
        const counts = witnessInfo.counts || {};
        if (witnessInfo.identical) {
          note.textContent = t("review.compare_witness_identical");
        } else if (witnessInfo.substantively_identical && (counts.variant || 0) > 0) {
          note.textContent = t("review.compare_witness_variants_only", { variant: numberText(counts.variant) }, counts.variant);
        } else if ((counts.variant || 0) > 0) {
          note.textContent = t(keys.countsVariants, {
            base: numberText(counts.base_only || 0),
            self: numberText(counts.witness_only || 0),
            variant: numberText(counts.variant),
          }, counts.variant);
        } else {
          note.textContent = t(keys.counts, {
            base: numberText(counts.base_only || 0),
            self: numberText(counts.witness_only || 0),
          });
        }
      }
      card.append(note);
    }
  }

  const candidateSitesView = {
    section: compareSitesSection, heading: compareSitesHeading, headingId: "review-compare-sites-heading",
    note: compareSitesNote, wrap: compareSitesWrap, legend: "review-compare-legend",
  };
  const pasteSitesView = {
    section: byId("paste-compare-sites"), heading: byId("paste-compare-sites-heading"),
    headingId: "paste-compare-sites-heading", note: byId("paste-compare-sites-note"),
    wrap: byId("paste-compare-sites-wrap"), legend: "paste-compare-legend",
  };

  function renderComparisonSites(comparison, count, view = candidateSitesView) {
    const { section, heading, note, wrap } = view;
    if (!section || !wrap) return;
    if (!comparison?.available || !Array.isArray(comparison.sites) || !comparison.sites.length) {
      section.classList.add("is-hidden");
      wrap.replaceChildren();
      if (note) note.classList.add("is-hidden");
      return;
    }
    section.classList.remove("is-hidden");
    if (heading) {
      const total = comparison.total_sites ?? comparison.sites.length;
      heading.textContent = t("review.compare_sites_heading", { count: numberText(total) }, total);
    }
    if (note) {
      const truncated = Boolean(comparison.sites_truncated);
      note.classList.toggle("is-hidden", !truncated);
      note.textContent = truncated
        ? t("review.compare_sites_truncated", {
            shown: numberText(comparison.sites.length),
            total: numberText(comparison.total_sites ?? comparison.sites.length),
          })
        : "";
    }

    const table = element("table");
    table.className = "review-compare-sites-table";
    const labelId = heading?.id || view.headingId || "";
    if (labelId) table.setAttribute("aria-labelledby", labelId);
    const colHeader = text => {
      const th = element("th", text);
      th.setAttribute("scope", "col");
      return th;
    };
    const thead = element("thead");
    const headRow = element("tr");
    headRow.append(
      colHeader(t("review.compare_site_pos")),
      colHeader(t("review.compare_slot_base", { n: 1 }))
    );
    for (let i = 1; i < count; i++) {
      headRow.append(colHeader(t("review.compare_slot_witness", { n: i + 1 })));
    }
    thead.append(headRow);
    const tbody = element("tbody");

    for (const site of comparison.sites) {
      const row = element("tr");
      const [s, e] = Array.isArray(site.base_src) ? site.base_src : [0, 0];
      const posCell = element("th");
      posCell.setAttribute("scope", "row");
      posCell.className = "diff-site-pos";
      const posLabel = element("span", positionLabel(s, e));
      posCell.append(posLabel);
      if (site.context_before || site.context_after) {
        const ctx = element("span", ` ${site.context_before || ""}·${site.context_after || ""}`);
        ctx.className = "diff-site-ctx";
        ctx.lang = "lzh";
        posCell.append(ctx);
      }
      row.append(posCell);

      const baseCell = element("td");
      if (site.base_text) {
        const baseSpan = element("span", site.base_text);
        baseSpan.lang = "lzh";
        baseCell.append(baseSpan);
      } else {
        const absent = element("span", t("review.compare_site_absent"));
        absent.className = "diff-site-absent";
        baseCell.append(absent);
      }
      row.append(baseCell);

      const readings = Array.isArray(site.readings) ? site.readings : [];
      for (let i = 1; i < count; i++) {
        const reading = readings.find(entry => entry.index === i) || readings[i - 1];
        const cell = element("td");
        if (!reading || reading.status === "unavailable") {
          const na = element("span", t("review.compare_site_na"));
          na.className = "diff-site-na";
          cell.append(na);
        } else if (reading.status === "equal") {
          const same = element("span", t("review.compare_site_same"));
          same.className = "diff-site-same";
          cell.append(same);
        } else if (reading.status === "omit") {
          const omit = element("span", t("review.compare_site_omit"));
          omit.className = "diff-site-omit";
          cell.append(omit);
        } else {
          const span = diffNode(reading.status === "variant" ? "variant" : "insert", reading.text, view.legend);
          span.lang = "lzh";
          cell.append(span);
        }
        row.append(cell);
      }
      tbody.append(row);
    }

    table.append(thead, tbody);
    wrap.replaceChildren(table);
  }

  const candidateToolbarView = {
    toolbar: compareToolbar, options: compareOptions, ignore: ignorePunctInput, variants: variantsInput,
    variantName: variantNameEl, pickVariants: pickVariantsBtn, clearVariants: clearVariantsBtn, legend: compareLegend,
    legendVariant: compareLegendVariant, legendIgnored: byId("review-compare-legend-ignored"), summary: compareSummary,
    keys: {
      unavailable: "review.compare_diff_unavailable",
      multiCounts: "review.compare_diff_multi_counts",
      multiCountsVariants: "review.compare_diff_multi_counts_variants",
      multiVariantsOnly: "review.compare_diff_multi_variants_only",
    },
  };
  // The paste dialog keeps its options visible before the first comparison,
  // so it has no toolbar or options element for the renderer to hide.
  const pasteToolbarView = {
    toolbar: null, options: null, ignore: byId("paste-compare-ignore-punct"),
    variants: byId("paste-compare-variants"), variantName: byId("paste-compare-variant-name"),
    pickVariants: byId("paste-compare-pick-variants"), clearVariants: byId("paste-compare-clear-variants"), legend: byId("paste-compare-legend"),
    legendVariant: byId("paste-compare-legend-variant"), legendIgnored: byId("paste-compare-legend-ignored"), summary: pasteSummary,
    keys: {
      unavailable: "paste.need_two",
      multiCounts: "paste.diff_multi_counts",
      multiCountsVariants: "paste.diff_multi_counts_variants",
      multiVariantsOnly: "paste.diff_multi_variants_only",
    },
  };

  function syncClearVariantsButton(view) {
    if (!view?.clearVariants) return;
    const hide = !compareUserVariantLoaded;
    if (hide && document.activeElement === view.clearVariants) {
      keepFocus(view.pickVariants, view.clearVariants);
    }
    view.clearVariants.classList.toggle("is-hidden", hide);
  }

  function renderComparisonToolbar(comparison, count = 2, view = candidateToolbarView) {
    const { toolbar, options, ignore, variants, variantName, clearVariants, legend, legendVariant, legendIgnored, summary: summaryEl, keys } = view;
    if (!comparison) {
      if (toolbar) toolbar.classList.add("is-inactive");
      return;
    }
    if (toolbar) toolbar.classList.remove("is-inactive");
    const available = Boolean(comparison.available);
    if (options) options.classList.toggle("is-hidden", !available);
    if (!available) {
      if (legend) legend.classList.add("is-hidden");
      if (summaryEl) {
        if (comparison.error) {
          message(summaryEl, () => errorText(comparison.error, comparison), true);
        } else {
          message(summaryEl, () => t(keys.unavailable), false);
        }
      }
      return;
    }
    const hasTable = Boolean(comparison.variant_table);
    if (ignore) ignore.checked = Boolean(comparison.ignore_punctuation);
    if (variants) {
      variants.disabled = !hasTable;
      variants.checked = Boolean(comparison.group_variants);
    }
    if (variantName) {
      variantName.textContent = hasTable ? t("review.compare_variant_active", comparison.variant_table) : "";
      variantName.classList.toggle("is-hidden", !hasTable);
    }
    syncClearVariantsButton(view);
    if (legend) legend.classList.remove("is-hidden");
    if (legendVariant) legendVariant.classList.toggle("is-hidden", !comparison.group_variants);
    if (legendIgnored) legendIgnored.classList.toggle("is-hidden", !comparison.ignore_punctuation);
    if (summaryEl) {
      if (count === 2 && comparison.counts) {
        const counts = comparison.counts;
        if (comparison.identical) {
          message(summaryEl, () => t("review.compare_diff_identical"));
        } else if (comparison.substantively_identical && counts.variant > 0) {
          message(summaryEl, () => t("review.compare_diff_variants_only", { variant: numberText(counts.variant) }, counts.variant));
        } else if (comparison.group_variants && counts.variant > 0) {
          message(summaryEl, () => t("review.compare_diff_counts_variants", {
            left: numberText(counts.left_only || 0),
            right: numberText(counts.right_only || 0),
            variant: numberText(counts.variant),
          }, counts.variant));
        } else {
          message(summaryEl, () => t("review.compare_diff_counts", {
            left: numberText(counts.left_only || 0),
            right: numberText(counts.right_only || 0),
          }));
        }
      } else {
        const witnesses = comparison.compared_witness_count ?? Math.max(1, count - 1);
        const summary = comparison.summary || {};
        const variantSites = summary.variant_only_sites || 0;
        const substantiveSites = summary.substantive_sites || 0;
        const totalSites = comparison.total_sites ?? summary.total_sites ?? 0;
        if (comparison.identical) {
          message(summaryEl, () => t("review.compare_diff_identical"));
        } else if (comparison.substantively_identical && variantSites > 0) {
          message(summaryEl, () => t(keys.multiVariantsOnly, {
            witnesses: numberText(witnesses),
            sites: numberText(variantSites),
          }, witnesses));
        } else if (comparison.group_variants && variantSites > 0) {
          message(summaryEl, () => t(keys.multiCountsVariants, {
            witnesses: numberText(witnesses),
            sites: numberText(substantiveSites),
            variant: numberText(variantSites),
          }, witnesses));
        } else {
          message(summaryEl, () => t(keys.multiCounts, {
            witnesses: numberText(witnesses),
            sites: numberText(totalSites),
          }, witnesses));
        }
      }
    }
  }

  // A change event that ends without a new comparison (failed, or dropped by
  // run()) leaves its checkbox showing a value the next request will not send
  // unless this runs; every option change on screen ends with it.
  function syncCompareOptions(view) {
    if (view.ignore) view.ignore.checked = compareIgnorePunct;
    if (view.variants) view.variants.checked = compareGroupVariants;
    syncClearVariantsButton(view);
  }

  // Called only with a successful answer. The answer's options win when it
  // carries a comparison; otherwise the options sent are the ones in effect.
  function commitCompareOptions(comparison, options) {
    compareIgnorePunct = comparison?.available ? Boolean(comparison.ignore_punctuation) : options.ignore_punctuation;
    compareGroupVariants = comparison?.available ? Boolean(comparison.group_variants) : options.group_variants;
  }

  // overrides names the options this request changes; the rest are those of
  // the comparison on screen.
  async function loadComparison(ids, showModal = false, overrides = {}) {
    try {
      await requestComparison(ids, showModal, {
        ignore_punctuation: overrides.ignore_punctuation ?? compareIgnorePunct,
        group_variants: overrides.group_variants ?? compareGroupVariants,
      });
    } finally {
      syncCompareOptions(candidateToolbarView);
    }
  }

  // No comparison on screen: the dialog holds no cards, sites or summary, and
  // comparedIds is empty, so no option change re-runs a comparison.
  function setCollationStatus(target, value, isError = false) {
    if (!target) return;
    message(target, value, isError);
  }

  function clearComparisonView() {
    comparedIds = [];
    compareAvailable = false;
    byId("review-comparison").replaceChildren();
    renderComparisonSites(null, 0);
    compareLegend?.classList.add("is-hidden");
    if (compareSummary) message(compareSummary, "");
    setCollationStatus(compareExportStatus, "");
    syncCollationExportButtons();
  }

  // Newly chosen candidates open the dialog before the comparison answers, so
  // closing it can stop a long comparison; the previous comparison is cleared
  // rather than shown beside the new request.
  function openComparisonDialog() {
    clearComparisonView();
    compareToolbar?.classList.remove("is-inactive");
    compareOptions?.classList.add("is-hidden");
    if (!compareDialog.open) compareDialog.showModal();
  }

  async function requestComparison(ids, showModal, options) {
    if (ids.length < 2 || ids.length > 4) return;
    // run() would drop this request; leave the dialog as it is.
    if (busy) return;
    const bridge = api();
    if (showModal) openComparisonDialog();
    const errorTarget = compareDialog.open && compareSummary ? compareSummary : status;
    let selected;
    let comparison = null;
    if (typeof bridge.compare_review_candidates === "function") {
      const answer = await runComparison(
        compareDialog, compareSummary, () => bridge.compare_review_candidates(ids, options), errorTarget
      );
      if (answer?.cancelled) {
        clearComparisonView();
        return;
      }
      if (!answer || answer.error) return;
      selected = answer.candidates || [];
      comparison = answer.comparison || null;
      if (selected.length !== ids.length) {
        const present = new Set(selected.map(item => item.id));
        for (const id of ids) if (!present.has(id)) choices.delete(id);
        message(status, () => errorText("review_unavailable"), true);
        if (compareDialog.open) compareDialog.close();
        await render(pageOffset);
        return;
      }
    } else if (typeof bridge.review_candidate_details === "function") {
      const answer = await run(() => bridge.review_candidate_details(ids), errorTarget);
      if (!answer || answer.error) return;
      selected = answer.candidates || [];
      if (selected.length !== ids.length) {
        const present = new Set(selected.map(item => item.id));
        for (const id of ids) if (!present.has(id)) choices.delete(id);
        message(status, () => errorText("review_unavailable"), true);
        await render(pageOffset);
        return;
      }
    } else {
      selected = candidates.filter(item => choices.has(item.id));
      if (selected.length !== ids.length) return;
    }
    comparedIds = [...ids];
    compareAvailable = Boolean(comparison?.available);
    commitCompareOptions(comparison, options);
    const cards = selected.map(comparisonCard);
    if (comparison?.available) {
      applySegmentDiff(cards[0], comparison.base_spans || comparison.left_spans);
      const witnesses = Array.isArray(comparison.witnesses) ? comparison.witnesses : null;
      for (let i = 1; i < cards.length; i++) {
        const wInfo = witnesses ? witnesses[i - 1] : null;
        if (wInfo?.available) applySegmentDiff(cards[i], wInfo.spans);
        else if (!witnesses && i === 1 && comparison.right_spans) {
          applySegmentDiff(cards[1], comparison.right_spans);
        }
      }
    }
    const setAsBase = async index => {
      if (index <= 0 || index >= comparedIds.length || busy) return;
      const reordered = [...comparedIds];
      const [promoted] = reordered.splice(index, 1);
      reordered.unshift(promoted);
      await loadComparison(reordered, false);
      // A failed request leaves the old cards and the button in place.
      if (comparedIds[0] === promoted) focusBaseCard(byId("review-comparison"));
    };
    const witnesses = Array.isArray(comparison?.witnesses) ? comparison.witnesses : null;
    cards.forEach((cardNode, index) => {
      decorateComparisonCard(
        cardNode,
        index,
        index > 0 && witnesses ? witnesses[index - 1] : null,
        setAsBase
      );
    });
    byId("review-comparison").replaceChildren(...cards);
    renderComparisonToolbar(comparison, selected.length);
    renderComparisonSites(comparison, selected.length);
    setCollationStatus(compareExportStatus, "");
    syncCollationExportButtons();
  }

  // Pasted texts are compared verbatim and never saved; each box keeps its
  // slot number, so an empty box between filled ones stays an empty witness
  // instead of renumbering the texts after it.
  let pasteCompared = null;

  function pasteTexts() {
    const texts = pasteInputs.map(input => (input.value.trim() ? input.value : ""));
    let last = texts.length - 1;
    while (last > 0 && !texts[last]) last--;
    return texts.slice(0, last + 1);
  }

  function pasteCard(text) {
    const article = element("article");
    article.className = "review-item review-comparison-card";
    const excerpt = element("p");
    excerpt.className = "text review-comparison-excerpt";
    excerpt.lang = "lzh";
    const segment = element("span", text);
    segment.className = "segment";
    excerpt.append(segment);
    article.append(excerpt);
    return article;
  }

  function clearPasteResult() {
    pasteCompared = null;
    pasteAvailable = false;
    byId("paste-comparison")?.replaceChildren();
    renderComparisonSites(null, 0, pasteSitesView);
    pasteToolbarView.legend?.classList.add("is-hidden");
    setCollationStatus(pasteExportStatus, "");
    syncCollationExportButtons();
  }

  // Before the first comparison the toolbar renderer has not run, so the
  // options are set here; without this the variant toggle stays disabled
  // even when a variant table is active.
  function syncPasteOptions(variantTable) {
    const { ignore, variants, variantName, clearVariants } = pasteToolbarView;
    if (ignore) ignore.checked = compareIgnorePunct;
    if (variants) {
      variants.disabled = !variantTable;
      variants.checked = Boolean(variantTable) && compareGroupVariants;
    }
    if (variantName) {
      variantName.textContent = variantTable ? t("review.compare_variant_active", variantTable) : "";
      variantName.classList.toggle("is-hidden", !variantTable);
    }
    syncClearVariantsButton(pasteToolbarView);
  }

  // overrides works as in loadComparison.
  async function runPasteComparison(overrides = {}) {
    if (!pasteSummary) return;
    const options = {
      ignore_punctuation: overrides.ignore_punctuation ?? compareIgnorePunct,
      group_variants: overrides.group_variants ?? compareGroupVariants,
    };
    const texts = pasteTexts();
    if (!texts[0] || texts.length < 2) {
      clearPasteResult();
      message(pasteSummary, () => t("paste.need_two"), true);
      return;
    }
    const bridge = api();
    if (typeof bridge.compare_pasted_texts !== "function") return;
    const answer = await runComparison(
      pasteDialog, pasteSummary, () => bridge.compare_pasted_texts(texts, options), pasteSummary,
      "paste_compare_failed"
    );
    if (answer?.cancelled) {
      clearPasteResult();
      message(pasteSummary, "");
      return;
    }
    if (!answer || answer.error) return;
    const comparison = answer.comparison || null;
    commitCompareOptions(comparison, options);
    const cards = texts.map(pasteCard);
    if (comparison?.available) {
      applySegmentDiff(cards[0], comparison.base_spans, pasteSitesView.legend);
      const witnesses = Array.isArray(comparison.witnesses) ? comparison.witnesses : [];
      for (let i = 1; i < cards.length; i++) {
        if (witnesses[i - 1]?.available) applySegmentDiff(cards[i], witnesses[i - 1].spans, pasteSitesView.legend);
      }
    }
    const setAsBase = async index => {
      if (index <= 0 || index >= texts.length || busy) return;
      const values = pasteInputs.map(input => input.value);
      const [promoted] = values.splice(index, 1);
      values.unshift(promoted);
      values.forEach((value, i) => { pasteInputs[i].value = value; });
      const shown = pasteCompared;
      await runPasteComparison();
      // pasteCompared is replaced only by a comparison that answered; a failed
      // request leaves the old cards and the button in place.
      if (pasteCompared !== shown) focusBaseCard(byId("paste-comparison"));
    };
    const witnesses = Array.isArray(comparison?.witnesses) ? comparison.witnesses : null;
    cards.forEach((cardNode, index) => {
      decorateComparisonCard(
        cardNode, index, index > 0 && witnesses ? witnesses[index - 1] : null,
        texts[index] ? setAsBase : null, PASTE_NOTE_KEYS
      );
    });
    pasteCompared = texts;
    pasteAvailable = Boolean(comparison?.available);
    byId("paste-comparison")?.replaceChildren(...cards);
    renderComparisonToolbar(comparison, texts.length, pasteToolbarView);
    renderComparisonSites(comparison, texts.length, pasteSitesView);
    setCollationStatus(pasteExportStatus, "");
    syncCollationExportButtons();
  }

  // With a pasted comparison on screen, an option change re-runs it and is kept
  // only if that run answers. With none on screen (or once the run finds fewer
  // than two texts and clears it) the options only describe the next request.
  async function applyPasteOptions(overrides) {
    try {
      if (pasteCompared) await runPasteComparison(overrides);
      if (!pasteCompared) {
        compareIgnorePunct = overrides.ignore_punctuation ?? compareIgnorePunct;
        compareGroupVariants = overrides.group_variants ?? compareGroupVariants;
      }
    } finally {
      syncCompareOptions(pasteToolbarView);
    }
  }

  async function render(offset = pageOffset, requestVersion = filterVersion) {
    const bridge = api();
    const usePager = typeof bridge.review_page === "function";
    const filters = readFilters();
    const active = hasActiveFilters(filters);
    const answer = await run(() => (
      usePager
        ? (active ? bridge.review_page(offset, PAGE_SIZE, filters) : bridge.review_page(offset, PAGE_SIZE))
        : bridge.review_items()
    ));
    if (!answer || answer.error || !dialog.open || requestVersion !== filterVersion) return;
    candidates = answer.candidates || [];
    pageOffset = typeof answer.offset === "number" ? answer.offset : 0;
    totalCandidates = typeof answer.total_candidates === "number"
      ? answer.total_candidates
      : candidates.length;
    unfilteredCandidates = typeof answer.unfiltered_candidates === "number"
      ? answer.unfiltered_candidates
      : totalCandidates;
    if (Array.isArray(answer.sources)) availableFilterSources = [...answer.sources];
    if (!totalCandidates) {
      choices.clear();
    } else if (!usePager) {
      const ids = new Set(candidates.map(item => item.id));
      for (const id of choices) if (!ids.has(id)) choices.delete(id);
    }
    const emptyKey = active && unfilteredCandidates > 0 ? "review.filter_empty" : "review.empty_candidates";
    byId("review-candidates").replaceChildren(
      ...(candidates.length ? candidates.map(candidateItem) : [element("p", t(emptyKey))])
    );
    byId("review-searches").replaceChildren(
      ...(answer.searches.length ? answer.searches.map(searchItem) : [element("p", t("review.empty_searches"))])
    );
    sync();
    return true;
  }

  async function changePage(button, offset) {
    // Both page buttons disable during the read. Keep the old page in place
    // until its replacement arrives, and respect focus moved during the wait.
    const heading = byId("review-candidates-heading");
    if (heading) {
      heading.tabIndex = -1;
      heading.focus({ preventScroll: true });
    }
    const origin = document.activeElement;
    const loaded = await render(offset);
    if (!dialog.open || document.activeElement !== origin) return;
    if (!loaded) {
      button.focus();
      return;
    }
    focusListPosition("review-candidates", "review-candidates-heading", 0, origin);
    byId("review-candidates").children[0]?.scrollIntoView?.({ block: "start" });
  }

  function cancelFilterChange() {
    if (filterTimer !== null) clearTimeout(filterTimer);
    filterTimer = null;
    filterVersion += 1;
  }

  function applyFilterChange({ debounce = false } = {}) {
    cancelFilterChange();
    const version = filterVersion;
    const update = async () => {
      filterTimer = null;
      await whenIdle();
      if (!dialog.open || version !== filterVersion) return;
      pageOffset = 0;
      await render(0, version);
    };
    if (debounce) filterTimer = setTimeout(update, QUERY_PAUSE_MS);
    else return update();
  }

  // article is the removed item's element in the list listId; the rebuilt
  // list gives focus to the item that takes its place.
  async function remove(id, article, listId, headingId) {
    const answer = await run(() => api().remove_review_item(id));
    if (answer?.id) {
      const index = Array.from(byId(listId)?.children || []).indexOf(article);
      choices.delete(id);
      candidateDrafts.delete(id);
      syncDraftNotice();
      await render(pageOffset);
      focusListPosition(listId, headingId, index);
    }
  }

  byId("review-open").addEventListener("click", async () => {
    cancelFilterChange();
    dialog.showModal();
    message(status, () => t("sources.loading"));
    setChangedSearch();
    resetFilters();
    pageOffset = 0;
    // A result card's "Save candidate" may still be in flight; run() would
    // drop this render and leave the notebook without its list.
    await whenIdle();
    await render(0);
    if (status.textContent === t("sources.loading")) message(status, "");
  });
  filterQueryInput?.addEventListener("compositionstart", cancelFilterChange);
  filterQueryInput?.addEventListener("compositionend", () => applyFilterChange({ debounce: true }));
  filterQueryInput?.addEventListener("input", event => {
    if (!event.isComposing) applyFilterChange({ debounce: true });
  });
  filterQueryInput?.addEventListener("search", () => {
    if (!filterQueryInput.value || filterTimer !== null) return applyFilterChange();
  });
  filterSourceSelect?.addEventListener("change", () => applyFilterChange());
  filterStatusSelect?.addEventListener("change", () => applyFilterChange());
  filterNotesCheck?.addEventListener("change", () => applyFilterChange());
  filterClearBtn?.addEventListener("click", () => {
    keepFocus(filterQueryInput, filterClearBtn);
    resetFilters();
    return applyFilterChange();
  });
  backupExportBtn?.addEventListener("click", async () => {
    if (busy || searchBusy || exportBusy) return;
    const bridge = api();
    if (
      typeof bridge.pick_review_backup_export_path !== "function"
      || typeof bridge.export_review_backup !== "function"
    ) return;
    message(status, () => t("export.working"));
    const prep = await run(() => bridge.pick_review_backup_export_path(t("review.backup_filetype")), status, "export_failed");
    if (!prep || prep.cancelled || prep.error) {
      if (prep?.cancelled) message(status, () => t("export.cancelled"));
      return;
    }
    const res = await run(async () => {
      let answer = await bridge.export_review_backup(prep.token, "");
      if (answer?.error === "export_exists" && answer.overwrite_token) {
        const confirmed = typeof askExportOverwrite === "function" && await askExportOverwrite(answer.path);
        if (!confirmed) {
          if (typeof bridge.cancel_export === "function") {
            try { await bridge.cancel_export("", answer.overwrite_token); } catch {}
          }
          return { cancelled: true };
        }
        answer = await bridge.export_review_backup("", answer.overwrite_token);
      }
      return answer || { error: "export_failed" };
    }, status, "export_failed");
    if (!res || res.error) return;
    if (res.cancelled) {
      message(status, () => t("export.cancelled"));
      return;
    }
    const total = (res.candidates || 0) + (res.searches || 0);
    message(status, () => t("review.backup_exported", { path: res.path, count: numberText(total) }, total));
  });
  backupImportBtn?.addEventListener("click", async () => {
    const bridge = api();
    if (typeof bridge.import_review_backup !== "function") return;
    const answer = await run(() => bridge.import_review_backup("merge", t("review.backup_filetype")));
    if (!answer || answer.error) return;
    if (answer.cancelled) {
      message(status, () => t("export.cancelled"));
      return;
    }
    const imp = answer.imported || {};
    const added = (imp.added_candidates || 0) + (imp.added_searches || 0);
    const skipped = (imp.skipped_candidates || 0) + (imp.skipped_searches || 0);
    await render(0);
    message(status, () => t("review.backup_imported", {
      added: numberText(added), skipped: numberText(skipped),
    }));
  });
  dialog.addEventListener("close", cancelFilterChange);
  dialog.addEventListener("cancel", event => { if (busy || exportBusy) event.preventDefault(); });
  dialog.querySelector(".dialog-close").addEventListener("click", event => {
    if (busy || exportBusy) event.preventDefault();
  });
  saveSearch.addEventListener("click", async () => {
    if (!draft || searchBusy) return;
    const answer = await run(() => api().save_review_search(draft), feedback);
    if (answer?.id) message(feedback, () => t("review.saved"));
  });
  if (reopenSaved) {
    reopenSaved.addEventListener("click", async () => {
      if (changedSearch) await restore(changedSearch, true, "reopen");
    });
  }
  accept.addEventListener("click", async () => {
    if (changedSearch) await restore(changedSearch, true, "current");
  });
  prevPage?.addEventListener("click", () => {
    if (!busy && pageOffset > 0) return changePage(prevPage, Math.max(0, pageOffset - PAGE_SIZE));
  });
  nextPage?.addEventListener("click", () => {
    if (!busy && pageOffset + candidates.length < totalCandidates) return changePage(nextPage, pageOffset + PAGE_SIZE);
  });
  compareButton.addEventListener("click", async () => {
    await loadComparison([...choices], true);
  });
  compareDialog.addEventListener("close", () => stopComparison(compareDialog));
  if (ignorePunctInput) {
    ignorePunctInput.addEventListener("change", async () => {
      await loadComparison(comparedIds, false, { ignore_punctuation: Boolean(ignorePunctInput.checked) });
    });
  }
  if (variantsInput) {
    variantsInput.addEventListener("change", async () => {
      await loadComparison(comparedIds, false, { group_variants: Boolean(variantsInput.checked) });
    });
  }
  if (pickVariantsBtn) {
    pickVariantsBtn.addEventListener("click", async () => {
      const bridge = api();
      if (typeof bridge.pick_compare_variant_table !== "function") return;
      const answer = await run(
        () => bridge.pick_compare_variant_table(t("review.compare_variant_filetype")),
        compareSummary || status
      );
      if (answer?.variant_table) {
        compareUserVariantLoaded = true;
        await loadComparison(comparedIds, false, { group_variants: true });
      }
    });
  }
  if (clearVariantsBtn) {
    clearVariantsBtn.addEventListener("click", async () => {
      const bridge = api();
      if (typeof bridge.clear_compare_variant_table !== "function") return;
      const answer = await run(() => bridge.clear_compare_variant_table(), compareSummary || status);
      if (!answer || answer.error) return;
      compareUserVariantLoaded = false;
      await loadComparison(comparedIds, false, answer.variant_table ? {} : { group_variants: false });
    });
  }
  if (pasteOpen && pasteDialog) {
    let pasteStatusRequest = 0;
    pasteOpen.addEventListener("click", async () => {
      const seq = ++pasteStatusRequest;
      if (!pasteDialog.open) pasteDialog.showModal();
      pasteInputs[0]?.focus();
      const bridge = api();
      if (typeof bridge.compare_variant_status !== "function") return;
      try {
        const answer = await bridge.compare_variant_status();
        if (seq !== pasteStatusRequest || !pasteDialog.open) return;
        if (!pasteCompared) syncPasteOptions(answer?.variant_table || null);
      } catch {
        if (seq !== pasteStatusRequest || !pasteDialog.open) return;
        syncPasteOptions(null);
      }
    });
    // Another call in flight (such as choosing a variant table) keeps the
    // dialog open; this dialog's comparison stops when the dialog closes.
    const keepOpen = () => busy && comparing?.dialog !== pasteDialog;
    pasteDialog.addEventListener("cancel", event => { if (keepOpen()) event.preventDefault(); });
    pasteDialog.querySelector(".dialog-close")?.addEventListener("click", event => {
      if (keepOpen()) event.preventDefault();
    });
    pasteDialog.addEventListener("close", () => stopComparison(pasteDialog));
    pasteRun?.addEventListener("click", () => runPasteComparison());
    const { ignore, variants } = pasteToolbarView;
    ignore?.addEventListener("change", async () => {
      await applyPasteOptions({ ignore_punctuation: Boolean(ignore.checked) });
    });
    variants?.addEventListener("change", async () => {
      await applyPasteOptions({ group_variants: Boolean(variants.checked) });
    });
    byId("paste-compare-pick-variants")?.addEventListener("click", async () => {
      const bridge = api();
      if (typeof bridge.pick_compare_variant_table !== "function") return;
      const answer = await run(
        () => bridge.pick_compare_variant_table(t("review.compare_variant_filetype")), pasteSummary
      );
      if (!answer?.variant_table) return;
      compareUserVariantLoaded = true;
      await applyPasteOptions({ group_variants: true });
      if (!pasteCompared) syncPasteOptions(answer.variant_table);
    });
    byId("paste-compare-clear-variants")?.addEventListener("click", async () => {
      const bridge = api();
      if (typeof bridge.clear_compare_variant_table !== "function") return;
      const answer = await run(() => bridge.clear_compare_variant_table(), pasteSummary);
      if (!answer || answer.error) return;
      compareUserVariantLoaded = false;
      await applyPasteOptions(answer.variant_table ? {} : { group_variants: false });
      if (!pasteCompared) syncPasteOptions(answer.variant_table);
    });
  }
  async function exportCollation(mode, fmt, statusTarget) {
    if (busy || searchBusy || exportBusy) return;
    const bridge = api();
    if (
      typeof bridge.pick_collation_export_path !== "function"
      || typeof bridge.export_collation !== "function"
    ) return;
    const dialogNode = mode === "candidates" ? compareDialog : pasteDialog;
    const request = {
      mode,
      format: fmt,
      options: {
        ignore_punctuation: compareIgnorePunct,
        group_variants: compareGroupVariants,
      },
      ...(mode === "candidates" ? { ids: [...comparedIds] } : { texts: [...(pasteCompared || [])] }),
    };
    const filetypeKey = fmt === "csv" ? "review.compare_export_csv_filetype" : "review.compare_export_md_filetype";
    setCollationStatus(statusTarget, () => t("export.working"), false);
    const prep = await runComparison(
      dialogNode,
      null,
      () => bridge.pick_collation_export_path(request, t(filetypeKey)),
      statusTarget || status,
      "export_failed",
    );
    if (!prep || prep.error || prep.cancelled) {
      if (prep?.cancelled) setCollationStatus(statusTarget, () => t("export.cancelled"), false);
      return;
    }
    const res = await run(async () => {
      let answer = await bridge.export_collation(prep.token, "");
      if (answer?.error === "export_exists" && answer.overwrite_token) {
        const confirmed = typeof askExportOverwrite === "function" && await askExportOverwrite(answer.path);
        if (!confirmed) {
          if (typeof bridge.cancel_export === "function") {
            try { await bridge.cancel_export("", answer.overwrite_token); } catch {}
          }
          return { cancelled: true };
        }
        answer = await bridge.export_collation("", answer.overwrite_token);
      }
      return answer || { error: "export_failed" };
    }, statusTarget || status, "export_failed");
    if (!res || res.error) return;
    if (res.cancelled) {
      setCollationStatus(statusTarget, () => t("export.cancelled"), false);
      return;
    }
    setCollationStatus(statusTarget, () => t("review.compare_export_done", { path: res.path }), false);
  }

  compareExportMd?.addEventListener("click", () => exportCollation("candidates", "md", compareExportStatus));
  compareExportCsv?.addEventListener("click", () => exportCollation("candidates", "csv", compareExportStatus));
  pasteExportMd?.addEventListener("click", () => exportCollation("pasted", "md", pasteExportStatus));
  pasteExportCsv?.addEventListener("click", () => exportCollation("pasted", "csv", pasteExportStatus));

  exportButton.addEventListener("click", () => {
    if (busy || !choices.size) return;
    void exportSnapshots({ review_ids: [...choices], format: "jsonl", sort: "source" },
      (value, state) => message(
        status,
        state?.type === "key" || state?.type === "error" ? () => exportStatusText(state) : value,
        state?.isError,
      ));
  });
  return {
    capture, card, sync, retranslate,
    bind: (panel, answer) => answers.set(panel, answer),
    clear: () => { setSearchDraft(null); sync(); },
  };
})();
