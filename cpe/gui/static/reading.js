// Presentation state belongs to this window. Search snapshots remain authoritative.
(() => {
  const byId = id => document.getElementById(id);
  const panels = byId("panels");
  const tools = byId("reading-tools");
  const area = byId("reading-area");
  const layout = byId("reading-view");
  const source = byId("reading-source");
  const fold = byId("fold-search");
  const dialog = byId("local-context-dialog");
  const wide = matchMedia("(min-width: 1100px)");
  const nav = document.querySelector(".top-nav");

  // Keep the submitted query separate from the draft the user may already be editing.
  const search = byId("search");
  const view = byId("view-toggle");
  const more = byId("more-toggle");
  const advanced = byId("advanced-toggle");
  const previewToggle = byId("pattern-preview-toggle");
  const patternTools = [advanced, byId("pattern-library-toggle"), previewToggle];
  const keep = byId("keep-search");
  const exit = byId("exit-reading");
  const settings = tools.querySelector("details");
  const expanded = button => button.getAttribute("aria-expanded") === "true";
  function disclose(button, open) {
    button.setAttribute("aria-expanded", String(open));
    byId(button.getAttribute("aria-controls")).hidden = !open;
  }
  function showTools(active) {
    for (const button of [view, more]) disclose(button, button === active);
    if (active !== view) settings.open = false;
  }
  for (const button of [view, more]) {
    button.onclick = () => showTools(expanded(button) ? null : button);
  }
  function showPatternPanel(active) {
    for (const button of patternTools) disclose(button, button === active);
    updatePreview();
  }
  for (const button of patternTools) {
    button.onclick = () => showPatternPanel(expanded(button) ? null : button);
  }
  keep.onchange = () => { if (keep.checked) setFolded(false); };
  const inReader = () => !exit.hidden;
  let exitSpaceFrame = null;

  function syncReadingExitSpace() {
    const style = document.documentElement?.style;
    if (!style) return;
    if (!inReader()) {
      if (style.getPropertyValue("--reading-exit-space")) style.removeProperty("--reading-exit-space");
      return;
    }
    const height = Math.ceil(exit.getBoundingClientRect().height);
    const space = `${height + 20}px`;
    if (style.getPropertyValue("--reading-exit-space") !== space) {
      style.setProperty("--reading-exit-space", space);
    }
  }

  function scheduleReadingExitSpace() {
    if (!inReader()) return;
    if (typeof requestAnimationFrame !== "function") {
      syncReadingExitSpace();
      return;
    }
    if (exitSpaceFrame !== null) return;
    exitSpaceFrame = requestAnimationFrame(() => {
      exitSpaceFrame = null;
      syncReadingExitSpace();
    });
  }

  if (typeof ResizeObserver === "function") new ResizeObserver(scheduleReadingExitSpace).observe(exit);
  else if (typeof window !== "undefined") window.addEventListener("resize", scheduleReadingExitSpace);

  function reader(active) {
    if (inReader() === active) return;
    const scroller = matchMedia("(min-width: 720px)").matches ? byId("main") : document.scrollingElement;
    const top = scroller.getBoundingClientRect().top;
    const anchor = [...panels.querySelectorAll(".card")].find(card =>
      card.offsetWidth && card.getBoundingClientRect().bottom > Math.max(0, top));
    const previous = anchor?.getBoundingClientRect().top;
    showTools(null);
    document.body.classList.toggle("reading-only", active);
    exit.hidden = !active;
    syncReadingExitSpace();
    if (anchor && scroller.scrollTop > 0) {
      scroller.scrollTop += anchor.getBoundingClientRect().top - previous;
    }
    (active ? exit : view).focus({preventScroll: true});
  }
  byId("focus-reading").onclick = () => reader(true);
  exit.onclick = () => reader(false);

  let pending = null;
  const invalidate = () => { pending = null; };
  search.addEventListener("input", invalidate);
  search.addEventListener("change", invalidate);
  search.addEventListener("click", invalidate, true);
  function summary() {
    const query = panels.querySelector(".panel-query");
    byId("submitted-query").textContent = query && !query.classList.contains("is-hidden")
      ? [...query.children].map(node => node.textContent).join(" · ") : "";
  }
  function hasResults(entries) {
    return entries.some(({answer}) => {
      const counts = answer?.session?.displayedCounts ?? answer?.pagination?.counts;
      return counts?.likely || counts?.less || answer?.likely?.length || answer?.less?.length;
    });
  }
  globalThis.workspaceUI = {
    busy(value) {
      byId("focus-reading").disabled = value;
      if (value && inReader()) reader(false);
    },
    begin(run) {
      pending = run;
      showTools(null);
      setFolded(false);
    },
    finish(run) {
      if (pending !== run) return;
      pending = null;
      if (keep.checked || currentView !== "search" || run.stopRequested || run.cleared ||
          run.presentationFailed || run.version !== searchVersion || document.querySelector("dialog:modal")) return;
      if (!hasResults(run.entries)) return;
      const focused = search.contains(document.activeElement);
      setFolded(true);
      if (focused) fold.focus({preventScroll: true});
    },
    reveal(field) {
      invalidate();
      reader(false);
      setFolded(false);
      if (field && byId("pattern-advanced").contains(field)) {
        showPatternPanel(advanced);
        if (byId("pattern-exclusions").contains(field) && !expanded(byId("pattern-toggle-exclusions"))) {
          byId("pattern-toggle-exclusions").click();
        }
      }
    },
    closePane() {
      if (area.contains(dialog)) dialog.close();
    },
    prepareCard(node) {
      // A missing excerpt boundary is evidence even when surrounding text is hidden.
      for (const badge of node.querySelectorAll(".ctx > .omitted")) {
        const context = badge.parentElement;
        const text = document.createElement("span");
        text.className = "context-text";
        text.append(...[...context.childNodes].filter(child => child !== badge));
        if (context.matches(".before")) context.append(text);
        else context.prepend(text);
      }
      const details = node.querySelector(".card-details");
      const citation = node.querySelector(".citation");
      const reference = node.querySelector(".text").hidden || !node.querySelector(".seg").textContent;
      if (reference) details.before(citation);
      details.hidden = (reference || citation.classList.contains("is-hidden")) &&
        node.querySelector("footer").classList.contains("is-hidden");
      details.open = byId("reading-slots").checked;
      const toggle = details.querySelector("summary");
      toggle.title = t("workspace.details");
      toggle.setAttribute("aria-label", t("review.item_action", {
        item: [node.dataset.number, node.querySelector(".src").textContent].join(" "),
        action: toggle.title,
      }));
      for (const button of node.querySelectorAll(".review-card-action, .card-compare, .card-context-open")) {
        button.title = button.textContent;
        const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        icon.setAttribute("viewBox", "0 0 24 24");
        icon.setAttribute("aria-hidden", "true");
        const path = document.createElementNS(icon.namespaceURI, "path");
        path.setAttribute("d", button.matches(".review-card-action")
          ? "M6 3h12v18l-6-4-6 4Z"
          : button.matches(".card-compare")
          ? "M3 5h7v14H3ZM14 5h7v14h-7Z"
          : "M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14");
        path.setAttribute("stroke", "currentColor");
        path.setAttribute("stroke-width", "1.7");
        icon.setAttribute("fill", "none");
        icon.append(path);
        button.prepend(icon);
      }
    }
  };
  byId("reading-slots").onchange = event => {
    panels.querySelectorAll(".card-details").forEach(details => { details.open = event.target.checked; });
  };
  byId("results-clear").addEventListener("click", () => {
    showTools(null);
    if (!panels.children.length) {
      setFolded(false);
      search.querySelector("input[name=mode]:checked").focus();
    }
  });
  function setFolded(value) {
    summary();
    byId("search").classList.toggle("reading-folded", value);
    fold.setAttribute("aria-expanded", String(!value));
    fold.dataset.i18n = value ? "reading.expand" : "reading.fold";
    fold.textContent = t(fold.dataset.i18n);
  }
  fold.onclick = () => {
    invalidate();
    const collapse = expanded(fold);
    setFolded(collapse);
    if (!collapse) search.scrollIntoView({block: "nearest"});
  };
  nav.addEventListener("click", event => {
    if (event.target.closest("[data-view]")) {
      invalidate();
      showTools(null);
      if (area.contains(dialog)) dialog.close();
      setFolded(false);
    }
  }, true);

  wide.addEventListener("change", () => {
    if (!wide.matches && area.contains(dialog)) dialog.close();
  });
  globalThis.openReadingPane = () => {
    if (!wide.matches || !byId("reading-split").checked) return false;
    area.append(dialog);
    return true;
  };
  dialog.addEventListener("close", () => {
    if (area.contains(dialog)) document.body.append(dialog);
  });
  byId("reading-split").onchange = () => {
    if (area.contains(dialog)) dialog.close();
  };

  // Keep the original nodes, including omitted-text badges, for exact restoration.
  const originals = new WeakMap();
  function align(line) {
    if (originals.has(line)) {
      const {nodes, parts} = originals.get(line);
      nodes[1].replaceChildren(...parts);
      line.replaceChildren(...nodes);
      originals.delete(line);
      line.classList.remove("kwic");
    }
    if (line.hidden || !["first", "second"].includes(layout.value)) return;
    const nodes = [...line.children];
    if (!nodes[1]?.matches(".seg")) return;
    const parts = [...nodes[1].childNodes];
    const anchor = nodes[1].querySelectorAll("mark.term")[layout.value === "first" ? 0 : 1];
    if (!anchor) return;
    originals.set(line, {nodes, parts});
    const left = document.createElement("span");
    const right = document.createElement("span");
    const index = parts.indexOf(anchor);
    left.append(nodes[0], ...parts.slice(0, index));
    right.append(...parts.slice(index + 1), nodes[2]);
    line.replaceChildren(left, anchor, right);
    line.classList.add("kwic");
  }
  layout.onchange = () => {
    panels.classList.toggle("dense", layout.value !== "cards");
    panels.querySelectorAll(".card .text").forEach(align);
  };
  function styleText() {
    const size = byId("reading-size").value;
    tools.querySelector("output").value = size;
    document.documentElement.style.setProperty("--reading-size", size + "px");
    document.documentElement.style.setProperty("--reading-leading", byId("reading-spacing").value);
    for (const name of ["sans", "context", "color"]) {
      document.body.classList.toggle("reading-" + name, byId("reading-" + name).checked);
    }
  }
  tools.addEventListener("input", styleText);
  styleText();

  source.onchange = () => {
    for (const panel of panels.children) {
      panel.classList.toggle("reading-filtered", !!source.value && panel.dataset.source !== source.value);
    }
    if (area.contains(dialog)) dialog.close();
  };
  function refreshSources(reset) {
    const selected = reset ? "" : source.value;
    const options = [...panels.children].map(panel =>
      new Option(panel.querySelector(".panel-title").textContent || panel.dataset.source, panel.dataset.source));
    source.replaceChildren(source.firstElementChild, ...options);
    source.hidden = options.length < 2;
    source.value = options.some(option => option.value === selected) ? selected : "";
    if (reset) {
      source.onchange();
      panels.classList.toggle("dense", layout.value !== "cards");
      if (!options.length) {
        reader(false);
        setFolded(false);
      }
    }
  }
  new MutationObserver(records => {
    const reset = records.some(record => record.target === panels);
    if (reset || records.some(record => record.target.matches(".panel-title"))) refreshSources(reset);
    if (reset || records.some(record => record.target.matches(".query-mode, .query-value"))) summary();
    if (!["first", "second"].includes(layout.value)) return;
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (node.nodeType !== 1 || !node.isConnected) continue;
        if (node.matches(".text")) align(node);
        else node.querySelectorAll(".card .text").forEach(align);
      }
    }
  }).observe(panels, {childList: true, subtree: true});

  const preview = byId("pattern-preview");
  const expression = byId("expression");
  const copy = byId("copy-pattern");
  const feedback = byId("copy-status");
  const previewError = byId("pattern-preview-error");
  function patternSummary() {
    const parts = [];
    const scope = byId("pattern-scope").value;
    if (scope === "clause") parts.push(t("search.pattern.scope_clause"));
    if (scope === "window") {
      const n = Number(byId("pattern-window").value);
      parts.push(Number.isInteger(n) && n > 0
        ? t("search.pattern.window_summary", { n: numberText(n) }, n)
        : t("search.pattern.err_window"));
    }
    const slots = [];
    byId("pattern-exclusions").querySelectorAll("input").forEach((input, index) => {
      if (input.value.trim()) slots.push(patternSlotName(index));
    });
    if (slots.length) parts.push(t("workspace.active", { slots: slots.join(", ") }));
    return parts.join(" · ");
  }
  function updatePreview() {
    const manual = mode() === "pattern" && !patternFile;
    const hasWord = manual && Boolean(byId("pattern-term-0")?.value.trim());
    const summary = byId("advanced-active");
    summary.textContent = manual ? patternSummary() : "";
    summary.hidden = !summary.textContent;
    advanced.hidden = Boolean(patternFile);
    if (advanced.hidden && expanded(advanced)) disclose(advanced, false);
    previewToggle.hidden = !hasWord;
    if (!hasWord) disclose(previewToggle, false);
    const save = byId("pattern-preset-save-toggle");
    if (patternFile && expanded(save)) showPresetSaveRow(false);
    const hideSave = !hasWord && !expanded(save);
    // Closing the row can return focus to Save after the first word was cleared.
    if (hideSave && document.activeElement === save) {
      byId(manual ? "pattern-term-0" : "pattern-library-toggle")?.focus();
    }
    save.hidden = hideSave;
    byId("pattern-preset-start").hidden = !manual || hasWord || expanded(save);
    feedback.textContent = "";
    if (preview.hidden) return;
    const result = buildPatternExpression();
    // Stays rendered while empty, or its message is not reliably announced; the
    // same message is not written again for every key.
    const error = result.errorKey ? t(result.errorKey, result.errorVars) : "";
    if (previewError.textContent !== error) previewError.textContent = error;
    copy.hidden = copy.disabled = expression.hidden = !result.expression;
    expression.value = result.expression || "";
  }
  for (const name of ["input", "change", "compositionend"]) {
    search.addEventListener(name, event => {
      if (!event.isComposing && event.target.closest("#pattern-advanced, #pattern-builder-steps, [name=mode]")) updatePreview();
    });
  }
  const observer = new MutationObserver(updatePreview);
  for (const id of ["pattern-builder-steps", "pattern-exclusions"]) {
    observer.observe(byId(id), {childList: true});
  }
  observer.observe(search, {attributes: true, attributeFilter: ["class"]});
  observer.observe(document.documentElement, {attributes: true, attributeFilter: ["lang"]});
  observer.observe(byId("pattern-preset-save-toggle"), {attributes: true, attributeFilter: ["aria-expanded"]});
  const writeCopyFeedback = text => {
    if (typeof setLiveStatusText === "function") setLiveStatusText(feedback, text, { reannounce: Boolean(text) });
    else feedback.textContent = text;
  };
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(expression.value);
      writeCopyFeedback(t("reading.copied"));
    } catch {
      expression.select();
      writeCopyFeedback(t("reading.manual"));
    }
  };

  document.addEventListener("keydown", event => {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229 ||
        currentView !== "search" || document.querySelector("dialog:modal")) return;
    if (event.key === "Escape" && event.repeat) return;
    if (event.key === "Escape") {
      // The pattern group being edited closes before anything open elsewhere.
      const group = search.contains(event.target) && mode() === "pattern" && patternTools.find(expanded);
      if (group) {
        showPatternPanel(null);
        group.focus();
      } else if (area.contains(dialog)) dialog.close();
      else if (inReader()) reader(false);
      else if (settings.open) {
        settings.open = false;
        settings.querySelector("summary").focus();
      } else if (expanded(view) || expanded(more)) {
        const trigger = expanded(view) ? view : more;
        showTools(null);
        trigger.focus();
      } else return;
      event.preventDefault();
      return;
    }
    if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey) {
      if (event.key.toLowerCase() === "k") {
        event.preventDefault();
        invalidate();
        showTools(null);
        reader(false);
        setFolded(false);
        [...search.querySelectorAll("#query, #first, .pattern-term-input")].find(input => input.offsetWidth && !input.disabled)?.focus();
      } else if (event.key === "Enter" && search.contains(event.target) && !event.repeat) {
        event.preventDefault();
        search.querySelector("button[type=submit]").click();
      }
      return;
    }
    if (event.target.closest("input, textarea, select, [contenteditable]") || event.ctrlKey || event.metaKey) return;
    if (event.altKey && ["ArrowDown", "ArrowUp"].includes(event.key)) {
      const cards = [...panels.querySelectorAll(".card")].filter(card => card.offsetWidth);
      if (!cards.length) return;
      event.preventDefault();
      const index = cards.indexOf(event.target.closest(".card"));
      const next = cards[Math.max(0, Math.min(cards.length - 1, index + (event.key === "ArrowDown" ? 1 : -1)))];
      focusResultCard(next);
    } else if (event.altKey && ["+", "=", "-"].includes(event.key) && panels.children.length) {
      event.preventDefault();
      const size = byId("reading-size");
      size.value = Number(size.value) + (event.key === "-" ? -1 : 1);
      styleText();
    }
  });
})();
