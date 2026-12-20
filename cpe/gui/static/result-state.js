// Page offsets are zero-based. Jump fields and card labels are one-based.
const resultState = (() => {
  function align(offset, size) {
    return Math.max(0, Math.floor(offset / size) * size);
  }

  function pageStartFor(number, size) {
    return align(number - 1, size);
  }

  function pageRange(offset, total, size) {
    const value = Number(offset || 0);
    const aligned = Number.isFinite(value) ? align(value, size) : 0;
    // After a new answer, a stored offset may point beyond the last row.
    const start = aligned >= total ? 0 : aligned;
    const shown = Math.min(start + size, total);
    return {
      start, shown, total, hideNav: total <= size,
      prevDisabled: start === 0, nextDisabled: shown >= total,
    };
  }

  function jumpNumber(value, total) {
    const entered = Number(value);
    if (!value.trim() || !Number.isFinite(entered)) return null;
    return Math.min(Math.max(Math.trunc(entered), 1), total);
  }

  function panelDateStats(answer) {
    // A session can have a newer revision than the one currently displayed.
    const session = answer?.session;
    const pagination = answer?.pagination;
    if (session || pagination) {
      const counts = session?.displayedCounts ?? pagination?.counts;
      const dates = session?.displayedDatedCounts ?? pagination?.dated_counts;
      const eraKinds = session?.displayedEraKinds ?? pagination?.era_kinds;
      const total = (counts?.likely || 0) + (counts?.less || 0);
      const dated = (dates?.likely || 0) + (dates?.less || 0);
      const kinds = Array.isArray(eraKinds) ? eraKinds : [];
      return { total, dated, kinds };
    }
    let total = 0, dated = 0;
    const kinds = new Set();
    for (const rows of [answer?.likely || [], answer?.less || []]) {
      for (const row of rows) {
        total++;
        if (!Number.isFinite(row?.era?.year)) continue;
        dated++;
        const kind = row.era.kind;
        if (typeof kind === "string" && kind) kinds.add(kind);
      }
    }
    return { total, dated, kinds: [...kinds] };
  }

  function effectivePanelSort(order, isLocal, entry, stats) {
    if (order !== "era" && order !== "era-desc") return "source";
    if (isLocal) return order;
    if (entry?.answer?.server_sort?.applied === order) return "source";
    if (entry?.sortReceivedOptIn === true && (stats?.dated || 0) > 0) return order;
    return "source";
  }

  // Answer arrays are immutable. A new answer naturally gets its own projections.
  const cache = new WeakMap();
  function sorted(rows, order) {
    if (order !== "era" && order !== "era-desc") return rows;
    let entry = cache.get(rows);
    if (entry?.[order]) return entry[order];
    const direction = order === "era-desc" ? -1 : 1;
    // Undated rows stay last in either direction. Ties keep source order.
    const result = rows.map((row, index) => ({
      row, index, key: Number.isFinite(row.era?.year) ? direction * row.era.year : Infinity,
    })).sort((a, b) => a.key - b.key || a.index - b.index).map(item => item.row);
    if (!entry) {
      entry = Object.create(null);
      cache.set(rows, entry);
    }
    entry[order] = result;
    return result;
  }

  return Object.freeze({
    pageStartFor, pageRange, jumpNumber, panelDateStats, effectivePanelSort, sorted,
  });
})();

if (typeof module !== "undefined" && module.exports) module.exports = resultState;
