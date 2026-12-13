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
    empty.hidden = count !== 0;
    form.querySelector("output").value = count + " / " + cards.length;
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

for (const button of document.querySelectorAll(".copy-code")) {
  const code = button.nextElementSibling.querySelector("code");
  const label = button.textContent;
  let timer;
  button.hidden = false;
  button.setAttribute("aria-live", "polite");
  button.onclick = async () => {
    try {
      await navigator.clipboard.writeText(code.textContent);
      button.textContent = button.dataset.success;
    } catch {
      const selection = window.getSelection();
      selection.selectAllChildren(code);
      button.textContent = button.dataset.fallback;
    }
    clearTimeout(timer);
    timer = setTimeout(() => { button.textContent = label; }, 3000);
  };
}
