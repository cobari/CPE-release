// Enhance the published examples without querying external providers.
const controls = document.querySelector(".sample-controls");
if (controls) {
  const buttons = controls.querySelectorAll("button");
  function selectSample(active) {
    for (const button of buttons) {
      button.setAttribute("aria-pressed", String(button === active));
      document.getElementById(button.getAttribute("aria-controls")).hidden = button !== active;
    }
  }
  for (const button of buttons) button.onclick = () => selectSample(button);
  selectSample(buttons[0]);
  controls.hidden = false;
}

const form = document.querySelector(".source-filter");
if (form) {
  const groups = document.querySelectorAll(".source-group[id^='region-']");
  const query = form.querySelector("input");
  const empty = form.querySelector(".filter-empty");
  const output = form.querySelector("output");
  const status = document.createElement("div");
  status.className = "sr-only";
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");
  status.setAttribute("aria-atomic", "true");
  form.append(status);
  let wasEmpty = false;
  const normalize = value => value.toLowerCase().replace(/\s+/g, " ").trim();
  const cards = Array.from(document.querySelectorAll(".source-card"), card => ({
    card, group: card.closest("section"), text: normalize(card.id.slice(3) + " " + card.textContent)
  }));
  function filter() {
    const terms = normalize(query.value).split(" ");
    const {region, feature} = form.elements;
    let count = 0;
    for (const {card, group, text} of cards) {
      card.hidden = (region.value && group.id !== region.value) ||
        (feature.value && card.dataset.feature !== feature.value) ||
        !terms.every(term => text.includes(term));
      if (!card.hidden) count++;
    }
    for (const group of groups) group.hidden = !group.querySelector(".source-card:not([hidden])");
    const isEmpty = count === 0;
    empty.hidden = !isEmpty;
    const summary = count + " / " + cards.length;
    if (output.value !== summary) output.value = summary;
    if (isEmpty && !wasEmpty) status.textContent = empty.textContent.trim();
    else if (!isEmpty && wasEmpty) status.textContent = "";
    wasEmpty = isEmpty;
  }
  function reveal(id) {
    const target = document.getElementById(id);
    if (target?.closest("[hidden]")) {
      form.reset();
      filter();
      target.scrollIntoView();
    }
  }
  document.querySelector(".jump-nav").addEventListener("click", event => {
    const link = event.target.closest("a");
    if (link) reveal(link.hash.slice(1));
  });
  window.addEventListener("hashchange", () => reveal(location.hash.slice(1)));
  form.oninput = filter;
  form.onsubmit = event => event.preventDefault();
  form.onreset = () => requestAnimationFrame(filter);
  form.hidden = false;
  filter();
  reveal(location.hash.slice(1));
}

let copyIndex = 0;
for (const button of document.querySelectorAll(".copy-code")) {
  const block = button.nextElementSibling;
  const code = block?.querySelector("code");
  if (!code) continue;
  const headingId = block.getAttribute("aria-labelledby");
  if (!button.id) button.id = `copy-code-${++copyIndex}`;
  if (headingId) button.setAttribute("aria-labelledby", `${button.id} ${headingId}`);
  button.removeAttribute("aria-live");
  const bar = document.createElement("div");
  bar.className = "copy-bar";
  const status = document.createElement("span");
  status.className = "copy-status";
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");
  status.setAttribute("aria-atomic", "true");
  button.parentNode.insertBefore(bar, button);
  bar.append(button, status);
  button.hidden = false;
  let timer;
  let frame;
  const announce = message => {
    clearTimeout(timer);
    if (frame) cancelAnimationFrame(frame);
    status.textContent = "";
    frame = requestAnimationFrame(() => {
      frame = 0;
      status.textContent = message;
    });
    timer = setTimeout(() => { status.textContent = ""; }, 3000);
  };
  button.onclick = async () => {
    try {
      await navigator.clipboard.writeText(code.textContent);
      announce(button.dataset.success || "");
    } catch {
      const selection = window.getSelection();
      selection.selectAllChildren(code);
      announce(button.dataset.fallback || "");
    }
  };
}
