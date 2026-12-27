// Offline layout and interaction checks for a distribution checkout.
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");

const siteArg = process.argv[2];
if (!siteArg) {
  console.error("Usage: node scripts/check-site-layout.cjs <site-docs-dir>");
  process.exit(1);
}
const root = path.resolve(siteArg);
if (!fs.existsSync(root) || !fs.statSync(root).isDirectory()) {
  console.error(`Site docs directory does not exist: ${root}`);
  process.exit(1);
}
const { chromium } = require("playwright");
const languages = ["en", "ko", "ja", "vi", "zh-hans", "zh-hant"];
const sections = ["", "databases", "patterns", "mcp"];
const widths = [320, 360, 390, 480, 481, 640, 641, 768, 860, 861, 899, 900,
  1024, 1050, 1051, 1200, 1440, 1920];

function measure({ language, section, enlarged }) {
  const errors = [];
  const all = selector => [...document.querySelectorAll(selector)];
  const box = element => element.getBoundingClientRect();
  document.documentElement.style.fontSize = enlarged ? "150%" : "";
  if (document.documentElement.scrollWidth > innerWidth + 1) errors.push("page overflow");
  for (const [nav, count] of [[".languages", 6], [".guide-nav", 4]]) {
    const links = all(nav + " a");
    if (links.length !== count || all(nav + " [aria-current]").length !== 1) {
      errors.push(nav + " missing link or selection");
    }
    const list = box(document.querySelector(nav + " ul"));
    for (const link of links) {
      const rect = box(link);
      if (rect.left < list.left - 1 || rect.right > list.right + 1 ||
          rect.height < 44 || link.scrollWidth > rect.width + 1) {
        errors.push(nav + " clipped " + link.textContent);
      }
    }
    if (innerWidth <= 640 && new Set(links.map(x => box(x).top)).size !== 2) {
      errors.push(nav + " mobile grid");
    }
  }
  // A command or option split across lines cannot be read or copied reliably.
  for (const code of all("main code")) {
    if (code.closest("pre") || !code.offsetParent) continue;
    const range = document.createRange();
    range.selectNodeContents(code);
    const rects = [...range.getClientRects()].filter(rect => rect.width);
    if (rects.some(rect => rect.top - rects[0].top > rects[0].height / 2)) {
      errors.push("split code " + code.textContent);
    }
    const block = code.closest("p, li, td, th, h1, h2, h3, summary");
    if (block && box(code).right > box(block).right + 1) {
      errors.push("clipped code " + code.textContent);
    }
  }
  if (section === "patterns" && language !== "en") {
    const units = all("h1 .pattern-unit");
    if (units.length !== 2 || units.some(unit => !unit.querySelector(".pattern") ||
        unit.scrollWidth > unit.clientWidth + 1)) errors.push("detached example punctuation");
  }
  if (section === "") {
    const marks = all(".samples mark");
    if (!marks.length) errors.push("missing .samples mark");
    for (const mark of marks) {
      const style = getComputedStyle(mark);
      const weight = Number(style.fontWeight);
      if (
        style.borderBottomStyle === "none" ||
        Number.isNaN(Number.parseFloat(style.borderBottomWidth)) ||
        Number.parseFloat(style.borderBottomWidth) < 1 ||
        Number.isNaN(weight) ||
        weight < 600
      ) {
        errors.push("sample mark relies on color alone");
        break;
      }
    }
  }
  for (const summary of all(".disclosure > summary")) {
    if (box(summary).height < 44) errors.push("small summary " + summary.textContent);
  }
  if (section !== "databases") return errors;
  if (!enlarged && box(document.querySelector(".guide-download a")).bottom > innerHeight) {
    errors.push("download below initial viewport");
  }
  const controls = all(".source-filter :is(input,select,button)").map(box);
  if (controls.length !== 4 || controls.some(r => r.height < 44 ||
      Math.abs(r.height - controls[0].height) > 1)) errors.push("unequal filters");
  for (const fieldControl of all(".source-filter :is(input,select)")) {
    if (!fieldControl.labels?.length || fieldControl.hasAttribute("aria-label")) {
      errors.push("filter control missing explicit label");
    }
  }
  const searchInput = document.querySelector('.source-filter input[type="search"]');
  if (searchInput) {
    const ph = getComputedStyle(searchInput, "::placeholder");
    const parseRgb = value => {
      const m = value.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
      return m ? m.slice(1, 4).map(Number) : null;
    };
    const luminance = rgb => {
      const lin = rgb.map(v => {
        const s = v / 255;
        return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
    };
    const fg = parseRgb(ph.color);
    const bg = parseRgb(getComputedStyle(searchInput).backgroundColor);
    const ratio = fg && bg
      ? (Math.max(luminance(fg), luminance(bg)) + 0.05) / (Math.min(luminance(fg), luminance(bg)) + 0.05)
      : 0;
    if (Number(ph.opacity) < 1 || ratio < 4.5) {
      errors.push("low filter placeholder contrast");
    }
  }
  const reset = controls.at(-1);
  const count = box(document.querySelector(".source-filter output"));
  if (Math.abs(reset.top + reset.height / 2 - count.top - count.height / 2) > 1 ||
      reset.right > count.left) errors.push("detached filter count");
  for (const title of all(".source-card h3")) {
    const anchor = title.parentElement.querySelector(".source-anchor");
    if (box(title).right > box(anchor).left + 1 || title.scrollWidth > title.clientWidth + 1) {
      errors.push("source heading overlaps link");
    }
    if (language !== "ko") continue;
    const walker = document.createTreeWalker(title, NodeFilter.SHOW_TEXT);
    const lines = new Map();
    const range = new Range();
    let node;
    while ((node = walker.nextNode())) {
      for (let i = 0; i < node.length; i++) {
        range.setStart(node, i);
        range.setEnd(node, i + 1);
        const rect = range.getBoundingClientRect();
        if (rect.width) lines.set(rect.top, (lines.get(rect.top) || "") + node.data[i]);
      }
    }
    if ([...lines.values()].some(line => line.trim().length === 1)) {
      errors.push("isolated character in " + title.textContent);
    }
  }
  return errors;
}

async function checkSampleButtons(page) {
  const buttons = page.locator(".sample-controls button");
  const count = await buttons.count();
  if (count < 2) throw new Error("Missing sample choices at " + page.url());
  try {
    for (const forcedColors of ["none", "active"]) {
      await page.emulateMedia({ forcedColors });
      for (let selected = 0; selected < count; selected++) {
        await buttons.nth(selected).press("Space");
        const valid = await buttons.evaluateAll((items, index) => items.every((button, i) => {
          const sample = document.getElementById(button.getAttribute("aria-controls"));
          const underlined = getComputedStyle(button).textDecorationLine.includes("underline");
          return button.getAttribute("aria-pressed") === String(i === index) &&
            underlined === (i === index) && sample && sample.hidden === (i !== index);
        }), selected);
        if (!valid) {
          throw new Error(`Sample ${selected + 1} selection mismatch (forced colors ${forcedColors}) at ${page.url()}`);
        }
      }
    }
  } finally {
    await page.emulateMedia({ forcedColors: "none" });
  }
}

async function checkSourceLinks(page, language) {
  const permalink = {
    en: /Permalink to/, ko: /항목 링크/, ja: /への固定リンク/,
    "zh-hans": /的永久链接/, "zh-hant": /的永久連結/, vi: /Liên kết đến mục/,
  }[language];
  const cards = await page.locator(".source-card").evaluateAll(items => items.map(card => ({
    id: card.id,
    name: [card.querySelector(".source-provider-link a"), card.querySelector("h3")]
      .map(node => node.innerText.trim()).join(" ").replace(/\s+/g, " "),
  })));
  const anchors = page.locator(".source-anchor").and(page.getByRole("link", { name: permalink }));
  if (!cards.length || await anchors.count() !== cards.length) {
    throw new Error("Missing localized permalink label at " + page.url());
  }
  for (const { id, name } of cards) {
    const provider = page.locator("#" + id + " .source-provider-link");
    if (await provider.getByRole("link", { name, exact: true }).count() !== 1) {
      throw new Error("Provider link needs its visible label and heading at " + page.url() + "#" + id);
    }
  }
}

async function checkFilter(page) {
  const form = page.locator(".source-filter");
  const total = await page.locator(".source-card").count();
  const query = form.locator("input");
  const output = form.locator("output");
  const status = form.locator('[role="status"]');
  const outLabel = await output.getAttribute("aria-label");
  if (!outLabel || !outLabel.trim() || await output.getAttribute("aria-live") !== "polite") {
    throw new Error("Missing accessible label or live attribute on filter output at " + page.url());
  }
  if (await status.innerText() !== "") {
    throw new Error("Non-empty initial filter live status at " + page.url());
  }
  await query.focus();
  await query.fill("no-match-cpe-000000");
  const expectedEmpty = (await form.locator(".filter-empty").innerText()).trim();
  if (!await form.locator(".filter-empty").isVisible() ||
      await page.locator(".source-card:visible").count() !== 0 ||
      await output.innerText() !== "0 / " + total ||
      (await status.innerText()).trim() !== expectedEmpty ||
      !await query.evaluate(el => el === document.activeElement)) {
    throw new Error("Missing empty result feedback at " + page.url());
  }
  await form.locator("button").click();
  await form.locator(".filter-empty").waitFor({ state: "hidden" });
  if (await page.locator(".source-card:visible").count() !== total ||
      (await status.innerText()).trim() !== "") {
    throw new Error("Incomplete filter reset at " + page.url());
  }
}

// Long notes start closed. A search, a link to a card and a link into its notes
// must each still show them, and nothing needed before a click may be hidden.
async function checkSourceNotes(page) {
  const fail = message => { throw new Error(message + " at " + page.url()); };
  const url = page.url().split("#")[0];
  const cards = await page.locator(".source-card").evaluateAll(items => items.map(card => {
    const notes = card.querySelector(":scope > details");
    const link = card.querySelector(".source-provider-link a");
    const outside = node => Boolean(node) && !node.closest("details");
    const shown = card.textContent.replace(notes?.textContent ?? "", "").toLowerCase();
    const words = (notes?.querySelector("p")?.textContent ?? "").toLowerCase().match(/[\p{L}\p{N}]{3,}/gu) ?? [];
    return {
      id: card.id,
      word: words.find(word => !shown.includes(word) && !card.id.includes(word)),
      open: notes?.open,
      complete: Boolean(notes?.querySelector("summary")?.textContent.trim()) &&
        outside(link) && outside(card.querySelector(".source-meta")),
      unwarned: link?.protocol === "http:" &&
        !(outside(card.querySelector(".source-caution")) &&
          card.querySelector(".source-caution").textContent.includes("HTTP")),
    };
  }));
  for (const card of cards) {
    if (!card.complete || card.open) fail("Card details missing, open or hiding its link " + card.id);
    if (card.unwarned) fail("Hidden unencrypted HTTP warning " + card.id);
    if (!card.word) fail("No searchable word in the notes of " + card.id);
  }
  const query = page.locator(".source-filter input");
  const isOpen = id => page.locator(`#${id} > details`).evaluate(node => node.open);
  for (const { id, word } of cards) {
    await query.fill(word);
    if (!await page.locator("#" + id).isVisible() || !await isOpen(id)) {
      fail(`Search for ${word} does not show the notes of ${id}`);
    }
  }
  await query.fill("");
  if (await page.locator(".source-card > details[open]").count()) fail("Notes stay open after a search");

  const last = cards.at(-1).id;
  for (const target of [last, last + "-notes"]) {
    await page.goto("about:blank");
    await page.goto(url + "#" + target);
    if (!await isOpen(last)) fail("Link does not open notes #" + target);
  }
  const { id } = cards[0];
  const permalink = page.locator(`#${id} .source-anchor`);
  for (let visit = 0; visit < 2; visit++) {
    await permalink.click();
    if (!await isOpen(id)) fail("Permalink does not open notes of " + id);
    await page.locator(`#${id} summary`).click();
    if (await isOpen(id)) fail("Notes do not close for " + id);
  }
}

async function main() {
  const browser = await chromium.launch({ channel: process.env.CPE_BROWSER_CHANNEL });
  const errors = [];
  let checks = 0;
  try {
    const page = await browser.newPage({ reducedMotion: "reduce" });
    page.on("pageerror", error => errors.push(error.message));
    await page.route(/^https?:/, route => route.abort());
    for (const language of languages) {
      for (const section of sections) {
        const file = path.join(root, language === "en" ? "" : language, section, "index.html");
        await page.goto(pathToFileURL(file).href);
        await page.evaluate(() => document.fonts.ready);
        for (const enlarged of [false, true]) {
          for (const width of enlarged ? [390, 1280] : widths) {
            await page.setViewportSize({ width, height: width === 320 ? 640 : 844 });
            const findings = await page.evaluate(measure, { language, section, enlarged });
            for (const finding of findings) {
              errors.push([language, section, width, enlarged ? "150%" : "100%", finding].join(" "));
            }
            checks++;
          }
        }
        if (section === "") await checkSampleButtons(page);
        if (section === "databases") {
          await checkSourceLinks(page, language);
          await checkFilter(page);
          await checkSourceNotes(page);
        }
      }
    }
  } finally {
    await browser.close();
  }
  if (errors.length) throw new Error(errors.join("\n"));
  console.log("Site layout passed for " + checks + " configurations, all six filters and source notes.");
}

main().catch(error => { console.error(error); process.exitCode = 1; });
