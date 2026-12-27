// The same transitions run in the desktop page and the Node state tests.
const searchLifecycle = (() => {
  function start(version, entries) {
    return {
      version, entries, pending: new Set(), stopRequested: false, stopAck: "none",
      finished: false, cleared: false, statusText: "", presentationFailed: false,
      normalizationChanged: false,
    };
  }

  function track(run) {
    const token = {};
    run.pending.add(token);
    return token;
  }

  function accepts(run, owner, version) {
    return Boolean(run && owner === run && run.version === version
      && !run.finished && !run.stopRequested && !run.cleared && !run.normalizationChanged);
  }

  function canFinish(run, owner) {
    return Boolean(run && owner === run && !run.finished && !run.pending.size
      && !(run.stopRequested && run.stopAck === "pending"));
  }

  function requestStop(run, fromClear) {
    if (!run || run.finished) return false;
    if (fromClear) run.cleared = true;
    if (run.stopRequested) return false;
    run.stopRequested = true;
    run.stopAck = "pending";
    for (const entry of run.entries) {
      entry.stopped = true;
      if (!entry.answer) entry.answer = { stopped: true };
    }
    return true;
  }

  function errorCount(run) {
    return run.entries.filter(({ answer }) => !answer?.stopped
      && (answer?.error || answer?.session?.advanceError || answer?.continuation?.advanceError)).length;
  }

  // The source works; it does not take this search as it was entered.
  function onlyQueryErrors(run) {
    return run.entries.every(({ answer }) => answer?.stopped
      || !(answer?.session?.advanceError || answer?.continuation?.advanceError)
        && (!answer?.error || /^(empty|bad_query)$|_(query|short)$/.test(answer.error)));
  }

  function terminalStatus(run, version) {
    if (run.stopRequested) return run.cleared ? "" : "results.stopped";
    if (run.version !== version) return "";
    if (run.presentationFailed) return "error.source_internal";
    if (errorCount(run)) return onlyQueryErrors(run) ? "results.complete_query" : "results.complete_errors";
    return run.entries.some(entry => entry.source === "itkc" && entry.answer?.session?.state === "paused")
      ? "results.itkc_paused" : "results.complete";
  }

  function retryable(answer) {
    return ["network", "source_failed", "source_busy", "source_layout", "source_internal"].includes(answer?.error);
  }

  function canResume(run, entry, version, entries, busy) {
    return Boolean(!busy && run?.finished && run.version === version && !run.stopRequested
      && !run.cleared && !run.normalizationChanged && entry?.request && entries.includes(entry));
  }

  function restartSource(run, entry, version, entries, busy, sort) {
    if (!canResume(run, entry, version, entries, busy)) return false;
    if (sort === undefined) {
      if (!retryable(entry.answer)) return false;
    } else {
      if (!["source", "era", "era-desc"].includes(sort)) return false;
      entry.request = { ...entry.request, sort, generation: run.version };
      entry.sortReceivedOptIn = false;
    }
    // A stale retry must leave the last answer intact. Otherwise the panel
    // shows a pending request that the generation guard will never dispatch.
    entry.answer = null;
    run.finished = false;
    run.stopAck = "none";
    run.presentationFailed = false;
    return true;
  }

  function normalizationBlocked(normalizing, searching, localBusy, entries) {
    return normalizing || searching || localBusy
      || entries.some(entry => entry.answer?.continuation?.applying);
  }

  function applyNormalization(run, version, response) {
    if (!response || response.cancelled || response.error || response.changed === false) return version;
    const next = Number.isSafeInteger(response.generation)
      ? Math.max(version + 1, response.generation) : version + 1;
    if (run && !run.stopRequested && !run.cleared) run.normalizationChanged = true;
    return next;
  }

  return Object.freeze({
    start, track, accepts, canFinish, requestStop, errorCount, terminalStatus,
    retryable, canResume, restartSource, normalizationBlocked, applyNormalization,
  });
})();

if (typeof module !== "undefined" && module.exports) module.exports = searchLifecycle;
