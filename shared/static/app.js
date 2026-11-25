"use strict";

// ---------- helpers ----------
const $ = (sel, el = document) => el.querySelector(sel);

function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, "");
    else if (v !== false && v != null) el.setAttribute(k, v);
  }
  el.append(...kids.flat().filter((k) => k != null));
  return el;
}

// calls that wait on the local model: Dot shows it is working while they run
const MODEL_CALL = /\/(explain|ask|say|pickup|stages|test-connection|check-context)$|\/check\/\w+$|\/export\/reflection$|\/highlights\/suggest$|^\/graph\/(index|search|suggest)$|^\/dot\/talk$/;

// calls that ask the model to write: off while Dot sleeps (searching, highlights, notes and the canvas still work)
const AI_CALL = /\/(explain|ask|pickup|reflection)$|\/highlights\/suggest$|\/check\/\w+$|^\/jobs\/\d+\/run$|^\/dot\/talk$|^\/(?:space|char)\/say$/;
const ASLEEP = "I am asleep, so the AI is off. Click me and pick Wake up to use it.";

async function api(path, opts = {}) {
  if (AI_CALL.test(path) && buddy.asleep?.()) return { ok: false, error: ASLEEP, reply: ASLEEP, text: "", sources: [] };
  const working = MODEL_CALL.test(path);
  if (working) buddy.busy(1);
  try {
    const r = await fetch(path, { ...opts, headers: { "Content-Type": "application/json", ...opts.headers } });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw Object.assign(new Error(r.statusText), { body, status: r.status });
    return body;
  } finally {
    if (working) buddy.busy(-1);
  }
}

// ---------- model status chip ----------
const chip = $("#model-chip");
const chipLabel = $("#model-chip .chip-label");
let lastStatus = { status: "unknown", models: [] };

async function refreshChip() {
  chip.dataset.status = "checking";
  chipLabel.textContent = "Checking model";
  paintConn();
  try { lastStatus = await api("/model/status"); }
  catch { lastStatus = { status: "error", label: "App error", models: [] }; }
  const before = chip.dataset.prev;
  chip.dataset.status = chip.dataset.prev = lastStatus.status;
  chipLabel.textContent = chip.title = lastStatus.label;
  buddy.status(lastStatus.status);
  paintConn();
  if (lastStatus.status !== before) buddyOnStatus(lastStatus.status, before);
  return lastStatus;
}

function buddyOnStatus(now, before) {
  const toSettings = { label: "Open Settings", href: "#settings/connection" };
  if (now === "not_running") {
    buddy.say("I cannot reach the model. Start Unsloth on your Mac, then I can help with AI summaries and checks.",
      { mood: "worried", actions: [toSettings] });
  } else if (now === "wrong_key") {
    buddy.say("The model is running, but the API key is wrong. Paste the key that Unsloth shows.",
      { mood: "worried", actions: [toSettings] });
  } else if (now === "ready" && before && before !== "ready" && before !== "checking") {
    buddy.say("The model is back. We are good to go.", { mood: "happy" });
  }
}

// Pop up a page's greeting only the first time you visit it in this session.
const greeted = new Set();
function greet(key, text, opts = {}) {
  buddy.say(text, { ...opts, pop: !greeted.has(key) && opts.pop !== false });
  greeted.add(key);
}
chip.addEventListener("click", refreshChip);
setInterval(refreshChip, 30000);

// ---------- Discord chip: shown when a bot token is set; glows when the phone is connected, bounces while it makes a reply for Discord ----------
const dcChip = $("#discord-chip");
async function refreshDiscord() {
  let d;
  try { d = await fetch("/char/discord").then((r) => r.json()); } catch { d = { on: false }; }
  dcChip.hidden = !d.on;
  const state = !d.on ? "off" : d.replying ? "replying" : d.connected ? "on" : "connecting";
  dcChip.dataset.state = state;
  $("#discord-chip .dc-label").textContent = { replying: "Replying on Discord", on: "Discord", connecting: "Discord connecting" }[state] || "Discord";
  dcChip.title = { replying: "Writing a reply to your Discord message", on: `Connected to your phone${d.name ? " as " + d.name : ""}`, connecting: "Connecting to Discord" }[state] || "";
  setTimeout(refreshDiscord, state === "off" ? 15000 : 2000);
}
refreshDiscord();

// ---------- router ----------
const view = $("#view");
const pages = { library: renderLibrary, read: renderReader, graph: renderGraph, creatures: renderCreatures, space: () => renderSpace("/space"), char: () => renderSpace("/char"), verse: () => renderVerse(), settings: renderSettings };

function route() {
  const [name, arg, extra] = location.hash.replace(/^#/, "").split("/");
  if (!pages[name]) { location.hash = "#library"; return; }
  document.querySelectorAll("[data-nav]").forEach((a) =>
    a.classList.toggle("active", a.dataset.nav === (name === "char" ? "space" : name))); // /char is Dot's page
  libraryLeave();
  $("#page-extra").replaceChildren();
  view.replaceChildren();
  view.className = `page page-${name}`;
  buddy.hide();
  pages[name](arg, extra);
}
window.addEventListener("hashchange", route);

// ---------- Library ----------
const lib = { theme: "" }; // the Graph page sets theme to open the Library on that theme's shelf
let themeList = []; // [{id, name, color, papers}], loaded with the Library
const STATUSES = [["all", "All"], ["not_started", "Not started"], ["in_progress", "In progress"],
  ["notes_done", "Notes done"], ["reflection_done", "Reflection done"]];
const SORTS = [["date", "Presentation date"], ["opened", "Last opened"], ["title", "Title"], ["progress", "Progress"]];
const PRIMER = { not_made: "Not made", making: "Making", ready: "Ready", failed: "Failed" };

// Start (or follow) the AI summary for a paper. The server streams progress as Server-Sent Events;
// onEvent gets {state, done, total, step, error} each time. Resolves with the last event.
async function streamPrimer(id, onEvent) {
  if (buddy.asleep?.()) { const end = { state: "failed", error: ASLEEP }; onEvent?.(end); return end; }
  buddy.busy(1);
  let last = { state: "failed", error: "Could not reach the app. Is it still running?" };
  try {
    const r = await fetch(`/papers/${id}/primer`, { method: "POST" });
    if (!r.ok) throw new Error(String(r.status));
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      const parts = buf.split("\n\n");
      buf = parts.pop();
      for (const part of parts) if (part.startsWith("data: ")) { last = JSON.parse(part.slice(6)); onEvent?.(last); }
    }
  } catch { onEvent?.(last); } finally { buddy.busy(-1); }
  return last;
}
const primerLabel = (e) => (e.state === "making" ? (e.total ? `AI summary: step ${Math.min(e.done + 1, e.total)} of ${e.total}` : "AI summary: starting")
  : `AI summary ${PRIMER[e.state]?.toLowerCase() ?? ""}`);
const AI_SUMMARY_TIP = "A short summary of the paper, written by the AI model on your Mac. It is split into the reading steps and stays closed until you write your own notes.";

const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const daysFromToday = (iso) => Math.round((new Date(`${iso}T00:00`) - new Date(new Date().toDateString())) / 864e5);
function fmtDate(iso) {
  return new Date(`${iso}T00:00`).toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
}
function relDays(iso) {
  const d = daysFromToday(iso);
  if (d === 0) return "today";
  if (d === 1) return "tomorrow";
  if (d === -1) return "yesterday";
  return d > 0 ? `in ${d} days` : `${-d} days ago`;
}
function ago(ts) {
  if (!ts) return "Never";
  const min = Math.round((Date.now() - new Date(`${ts.replace(" ", "T")}Z`)) / 6e4);
  if (min < 1) return "Just now";
  if (min < 60) return `${min} min ago`;
  if (min < 60 * 24) return `${Math.round(min / 60)} h ago`;
  return `${Math.round(min / 1440)} days ago`;
}
function fmtSpent(sec) {
  const m = Math.round(sec / 60);
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
}

async function renderLibrary() {
  const [s, fw, list, th] = await Promise.all([api("/settings"), api("/frameworks"), api("/papers"), api("/themes")]);
  themeList = th.themes;
  if (!view.classList.contains("page-library")) return; // you left while it loaded
  view.append(libraryStage({ s, fw, list }));
  libRedraw = libraryRefresh;
  // a summary still being made (you came back mid-way): follow it so its chip counts up
  for (const p of list.papers.filter((x) => x.primer_status === "making")) {
    streamPrimer(p.id, (e) => { const el = document.querySelector(`[data-primer="${p.id}"]`); if (el) el.textContent = primerLabel(e); })
      .then(() => { if (location.hash.startsWith("#library") || !location.hash) libRedraw(); });
  }
}
let libRedraw = async () => {};

const nextTalk = (papers) => papers.filter((p) => p.presentation_date && daysFromToday(p.presentation_date) >= 0)
  .sort((a, b) => a.presentation_date.localeCompare(b.presentation_date))[0];

function filePicker() {
  const input = h("input", { type: "file", accept: "application/pdf,.pdf", hidden: true,
    onchange: () => input.files[0] && addPaper(input.files[0]) });
  return input;
}

const themeDot = (t) => h("i", { class: "tdot", style: `--tc:var(--theme-${t.color})` });

// The theme picker on a card: tick themes, or make a new one and put the paper in it at once.
function themePicker(p) {
  const menu = h("details", { class: "menu tpick" });
  const save = async (ids) => { await api(`/papers/${p.id}/themes`, { method: "PUT", body: JSON.stringify({ ids }) }); libRedraw(); };
  const name = h("input", { type: "text", placeholder: "New theme", maxlength: 40, "aria-label": "New theme for this paper" });
  menu.append(h("summary", { class: "pchip add", "aria-label": `Themes for ${p.title}` }, p.themes.length ? "Edit themes" : "+ Theme"),
    h("div", { class: "menu-list" },
      themeList.map((t) => h("label", { class: "tcheck" },
        h("input", { type: "checkbox", checked: p.themes.includes(t.id),
          onchange: (e) => save(e.target.checked ? [...p.themes, t.id] : p.themes.filter((x) => x !== t.id)) }),
        themeDot(t), t.name)),
      themeList.length ? h("hr") : null,
      h("form", { class: "tadd", onsubmit: async (e) => {
        e.preventDefault();
        try {
          const t = await api("/themes", { method: "POST", body: JSON.stringify({ name: name.value }) });
          await save([...p.themes, t.id]);
        } catch (x) { name.setCustomValidity(x.body?.detail?.errors?.name ?? "Could not add."); name.reportValidity(); name.setCustomValidity(""); }
      } }, name, h("button", { type: "submit", class: "btn ghost" }, "Add"))));
  return menu;
}

async function makePrimerFromLibrary(p) {
  document.querySelectorAll("details.menu[open]").forEach((d) => { d.open = false; });
  p.primer_status = "making"; libRedraw();
  const end = await streamPrimer(p.id, (e) => {
    const el = document.querySelector(`[data-primer="${p.id}"]`);
    if (el) { el.textContent = primerLabel(e); el.className = `pchip ${e.state}`; }
  });
  if (end.state === "ready") buddy.say(`The AI summary for "${p.title}" is ready. It stays closed in each step until you write your own notes.`, { mood: "happy" });
  else buddy.say(end.error || "The AI summary failed. Try again.", { mood: "worried" });
  libRedraw();
}

function rowMenu(p, s) {
  return h("details", { class: "menu" },
    h("summary", { "aria-label": `More actions for ${p.title}` }, "More"),
    h("div", { class: "menu-list" },
      h("button", { type: "button", onclick: () => detailsDialog(p, s, false) }, "Edit details"),
      h("button", { type: "button", onclick: async () => {
        await api(`/papers/${p.id}`, { method: "PATCH", body: JSON.stringify({ template: p.template === "slides" ? "paper" : "slides" }) });
        libRedraw();
      } }, p.template === "slides" ? "Read as a research paper" : "Read as lecture slides"),
      h("button", { type: "button", disabled: p.primer_status === "making", onclick: () => makePrimerFromLibrary(p) },
        p.primer_status === "ready" ? "Make AI summary again" : "Make AI summary"),
      h("button", { type: "button", onclick: () => exportDialog(p, "markdown") }, "Export Markdown"),
      h("button", { type: "button", onclick: () => exportDialog(p, "reflection") }, "Export reflection outline"),
      h("hr", {}),
      h("button", { type: "button", class: "danger", onclick: () => deleteDialog(p) }, "Delete")));
}
document.addEventListener("click", (e) => {
  document.querySelectorAll("details.menu[open]").forEach((d) => { if (!d.contains(e.target)) d.open = false; });
});

// ---------- adding a paper ----------
function enablePageDrop(page) {
  let depth = 0;
  page.addEventListener("dragenter", (e) => {
    e.preventDefault();
    if (depth++ === 0) { page.classList.add("dragging"); buddy.mood("surprised"); }
  });
  page.addEventListener("dragleave", () => {
    if (--depth === 0) { page.classList.remove("dragging"); buddy.mood("idle"); }
  });
  page.addEventListener("dragover", (e) => e.preventDefault());
  page.addEventListener("drop", (e) => {
    e.preventDefault(); depth = 0; page.classList.remove("dragging");
    const file = e.dataTransfer.files[0];
    if (file) addPaper(file);
  });
}

async function addPaper(file) {
  const msg = $(".upload-msg");
  const say = (text, cls = "") => { if (msg) { msg.textContent = text; msg.className = `small upload-msg ${cls}`; } };
  if (!/\.pdf$/i.test(file.name) && file.type !== "application/pdf") {
    buddy.say(`"${file.name}" is not a PDF. I can only read PDF files.`, { mood: "worried" });
    return say("Choose a PDF file.", "err");
  }
  say(`Adding ${file.name}`, "quiet");
  buddy.say("Reading the first page", { mood: "think", sticky: true });
  try {
    const paper = await api("/papers", { method: "POST", body: file,
      headers: { "Content-Type": "application/pdf", "X-Filename": encodeURIComponent(file.name) } });
    say("", "quiet");
    buddy.say("Got it. Check that I read the title and authors right.", { mood: "happy" });
    await libRedraw();
    detailsDialog(paper, await api("/settings"), true);
  } catch (e) {
    say(e.body?.detail ?? "The PDF could not be added.", "err");
    buddy.say(e.body?.detail ?? "I could not add that PDF.", { mood: "worried" });
  }
}

function detailsDialog(p, s, isNew) {
  const fields = [
    ["title", "Title", "text"], ["authors", "Authors", "text"], ["venue", "Venue and year", "text"],
    ["presenters", "Presenter(s) in class", "text"], ["presentation_date", "Presentation date", "date"],
    ["course", "Course", "text"], ["tags", "Tags", "text", "Separate tags with commas."],
  ];
  const inputs = {};
  const errors = {};
  const row = (key, label, el, help) => {
    errors[key] = h("span", { class: "status err" });
    el.id = `d-${key}`; el.name = key;
    return h("div", { class: "dfield" }, h("label", { for: el.id }, label), el,
      help ? h("span", { class: "quiet small" }, help) : null, errors[key]);
  };
  const body = fields.map(([key, label, type, help]) => {
    const value = key === "tags" ? p.tags.join(", ") : (p[key] ?? "");
    inputs[key] = h("input", { type, value });
    return row(key, label, inputs[key], help);
  });
  inputs.reflection_no = h("select", {}, h("option", { value: "" }, "None"),
    Array.from({ length: s.reflections_target }, (_, i) =>
      h("option", { value: String(i + 1), selected: p.reflection_no === i + 1 }, `Reflection ${i + 1}`)));
  body.push(row("reflection_no", "Reflection number", inputs.reflection_no));
  inputs.template = h("select", {}, [["paper", "Research paper, 10 steps"], ["slides", "Lecture slides, 8 steps"]]
    .map(([v, l]) => h("option", { value: v, selected: (p.template ?? "paper") === v }, l)));
  body.push(row("template", "Reading template", inputs.template, "Picked from the PDF. Your notes for each template are kept."));

  const dlg = h("dialog", { class: "dialog" });
  const form = h("form", { method: "dialog", onsubmit: async (e) => {
    e.preventDefault();
    Object.values(errors).forEach((el) => { el.textContent = ""; });
    const patch = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value.trim()]));
    patch.tags = patch.tags ? patch.tags.split(",") : [];
    patch.presentation_date ||= null;
    patch.reflection_no = patch.reflection_no ? Number(patch.reflection_no) : null;
    try {
      await api(`/papers/${p.id}`, { method: "PATCH", body: JSON.stringify(patch) });
      dlg.close(); libRedraw();
    } catch (err) {
      const errs = err.body?.detail?.errors ?? { title: "Could not save." };
      for (const [k, m] of Object.entries(errs)) (errors[k] ?? errors.title).textContent = m;
    }
  } },
    h("h2", {}, isNew ? "Check the details" : "Edit details"),
    h("p", { class: "quiet" }, isNew ? "These were read from the PDF. Fix anything that is wrong." : p.title),
    h("div", { class: "dgrid" }, body),
    h("div", { class: "dactions" },
      h("button", { type: "button", class: "btn ghost", onclick: () => dlg.close() }, isNew ? "Skip for now" : "Cancel"),
      h("button", { type: "submit", class: "btn" }, "Save details")));
  dlg.append(form);
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
}

function deleteDialog(p) {
  const dlg = h("dialog", { class: "dialog narrow" },
    h("h2", {}, "Delete this paper?"),
    h("p", {}, h("strong", {}, p.title)),
    h("p", { class: "quiet" }, "This deletes the PDF, your notes, the AI summary and the checks. You cannot undo it."),
    h("div", { class: "dactions" },
      h("button", { type: "button", class: "btn ghost", autofocus: true, onclick: () => dlg.close() }, "Keep it"),
      h("button", { type: "button", class: "btn danger", onclick: async () => {
        await api(`/papers/${p.id}`, { method: "DELETE" }).catch(() => {});
        dlg.close(); libRedraw();
        buddy.say("Deleted. The PDF and its notes are gone.", { mood: "idle" });
      } }, "Delete paper")));
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
}

// ---------- export ----------
// Shows the Markdown, then copy or download it. `before` lets the Reader save pending notes first.
async function exportDialog(p, kind, before) {
  document.querySelectorAll("details.menu[open]").forEach((d) => { d.open = false; });
  const outline = kind === "reflection";
  const status = h("p", { class: "quiet", role: "status" }, outline ? "Your model is sorting your notes into the sections..." : "Getting your notes...");
  const text = h("textarea", { class: "export-text", readonly: true, "aria-label": "Exported Markdown", hidden: true });
  const name = `${(p.title || "paper").replace(/[^\w\- ]+/g, "").trim().replace(/\s+/g, "-").slice(0, 60) || "paper"}${outline ? "-reflection" : ""}.md`;
  const copy = h("button", { type: "button", class: "btn ghost", disabled: true, onclick: async () => {
    await navigator.clipboard.writeText(text.value).then(() => { copy.textContent = "Copied"; }, () => { text.select(); copy.textContent = "Press Cmd+C to copy"; });
  } }, "Copy");
  const save = h("button", { type: "button", class: "btn", disabled: true, onclick: () => {
    const a = h("a", { href: URL.createObjectURL(new Blob([text.value], { type: "text/markdown" })), download: name });
    a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  } }, "Download .md");
  const dlg = h("dialog", { class: "dialog export" },
    h("h2", {}, outline ? "Reflection outline" : "Export notes"),
    h("p", {}, h("strong", {}, p.title)),
    outline ? h("p", { class: "quiet" }, "Every line is from your own notes. The model only chose which section each note goes in. It adds no new facts.") : null,
    status, text,
    h("div", { class: "dactions" },
      h("button", { type: "button", class: "btn ghost", onclick: () => dlg.close() }, "Close"), copy, save));
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  dlg.showModal();
  try {
    if (before) await before();
    const r = await api(`/papers/${p.id}/export/${kind}`);
    if (!r.ok) { status.textContent = r.error; return; }
    text.value = r.markdown; text.hidden = false; status.hidden = true;
    copy.disabled = save.disabled = false;
  } catch (e) {
    status.textContent = e.status === 404 ? "This paper is not in the library." : "Could not export. Try again.";
  }
}

// The Reader lives in reader.js.

// ---------- Settings ----------
const SETTINGS_SECTIONS = [
  ["connection", "Model connection"], ["generation", "Generation"], ["primer", "AI summary"],
  ["checker", "Checker"], ["copy", "Copy detector"], ["framework", "Framework"],
  ["course", "Course and reflections"], ["timer", "Timer"], ["appearance", "Appearance"], ["discord", "Discord"], ["data", "Data"],
];

async function renderSettings(section = "connection") {
  const menu = h("nav", { class: "submenu", "aria-label": "Settings sections" },
    SETTINGS_SECTIONS.map(([id, label]) => h("a", { href: `#settings/${id}`,
      class: id === section ? "active" : "", "aria-current": id === section ? "page" : false },
      h("span", {}, label))));
  const body = h("section", { class: "settings-body" });
  view.append(menu, body);
  const s = await api("/settings");
  if (section === "connection") {
    drawConnection(body, s);
    greet("settings", "Paste the URL and key that Unsloth shows, then press Test connection.", { pop: false });
  }
  else if (section === "primer") drawPrimerSettings(body, s);
  else if (section === "checker") drawCheckerSettings(body, s);
  else if (section === "discord") drawDiscordSettings(body, s);
  else body.append(
    h("h2", {}, SETTINGS_SECTIONS.find(([id]) => id === section)?.[1] ?? "Settings"),
    h("p", { class: "lede" }, "You can change these settings from phase 8."));
  if (section === "primer") buddy.say(AI_SUMMARY_TIP, { mood: "idle", pop: false });
}

function drawCheckerSettings(body, s) {
  const [a, b] = [h("span", { class: "status" }), h("span", { class: "status" })];
  const words = h("input", { type: "number", min: 20, max: 60, step: 5, value: s.hint_words,
    onchange: () => saveSetting("hint_words", Number(words.value), a) });
  const hints = h("select", { onchange: () => saveSetting("checker_hints", hints.value === "1", b) },
    h("option", { value: "1", selected: s.checker_hints }, "The verdict and a hint"), h("option", { value: "0", selected: !s.checker_hints }, "The verdict only"));
  body.append(h("h2", {}, "Checker"),
    h("p", { class: "lede" }, "Check my notes sends your notes for one step, and the paper, to the model on your Mac. It says correct, partial, wrong or missing for each field, and points to a page instead of giving the answer."),
    row("Hint length, in words (20 to 60)", words, a),
    row("Show", hints, b));
}

// the bot's token is never sent back here: the box stays empty and says whether one is saved; a new one replaces it
function drawDiscordSettings(body, s) {
  const [a, b] = [h("span", { class: "status" }), h("span", { class: "status" })];
  const tokenNote = () => s.has_discord_token ? "A token is saved. Paste a new one to replace it." : "Paste the bot's token";
  const token = h("input", { type: "password", value: "", placeholder: tokenNote(), autocomplete: "off", spellcheck: "false" });
  token.addEventListener("change", async () => { if (!token.value.trim()) return;
    if (await saveSetting("discord_token", token.value.trim(), a)) { s.has_discord_token = true; token.value = ""; token.placeholder = tokenNote(); } });
  const clear = h("button", { type: "button", class: "btn ghost", onclick: async () => {
    if (await saveSetting("discord_token", null, a)) { s.has_discord_token = false; token.placeholder = tokenNote(); } } }, "Remove");
  const owner = h("input", { type: "text", inputmode: "numeric", value: s.discord_owner_id, placeholder: "e.g. 123456789012345678", spellcheck: "false",
    onchange: () => saveSetting("discord_owner_id", owner.value.trim(), b) });
  body.append(h("h2", {}, "Discord"),
    h("p", { class: "lede" }, "Text the character from your phone. It answers only your Discord user id, and only in a direct message. The token stays in the database here and is never shown again."),
    row("Bot token", token, a, clear),
    row("Your Discord user id", owner, b));
}

function drawPrimerSettings(body, s) {
  const st = () => h("span", { class: "status" });
  const [a, b, c] = [st(), st(), st()];
  const panel = h("select", { onchange: () => saveSetting("primer_panel", panel.value, a) },
    [["after_writing", "Closed until I write something in the step"], ["click", "Closed, open with a click"], ["open", "Always open"]]
      .map(([v, t]) => h("option", { value: v, selected: s.primer_panel === v }, t)));
  const sentences = h("select", { onchange: () => saveSetting("primer_sentences", Number(sentences.value), b) },
    [1, 2, 3].map((n) => h("option", { value: n, selected: s.primer_sentences === n }, `${n} ${n === 1 ? "sentence" : "sentences"}`)));
  const auto = h("input", { type: "checkbox", class: "switch", checked: s.primer_auto, onchange: () => saveSetting("primer_auto", auto.checked, c) });
  body.append(h("h2", {}, "AI summary"),
    h("p", { class: "lede" }, AI_SUMMARY_TIP),
    row("AI summary panel", panel, a),
    row("Length of each part", sentences, b),
    row("Make it right after I add a paper", auto, c));
}

// Save one setting at once; show "Saved" or the error next to the control.
async function saveSetting(key, value, statusEl) {
  statusEl.className = "status";
  try {
    await api("/settings", { method: "PATCH", body: JSON.stringify({ [key]: value }) });
    statusEl.textContent = "Saved";
    statusEl.classList.add("ok");
    setTimeout(() => { if (statusEl.textContent === "Saved") statusEl.textContent = ""; }, 2000);
    return true;
  } catch (e) {
    statusEl.textContent = e.body?.detail?.errors?.[key] ?? "Could not save.";
    statusEl.classList.add("err");
    return false;
  }
}

function row(label, control, status, extra) {
  const id = `f-${Math.random().toString(36).slice(2, 8)}`;
  control.id = id;
  return h("div", { class: "field" },
    h("label", { class: "label", for: id }, label),
    h("div", { class: "control" }, control, extra), status);
}

// The connection display: a small graphite device, like Dot. It answers "can the app talk to the model, and how fast?"
const conn = { seconds: null, failed: false, model: "" };
const CONN_HINT = { not_running: "Start this engine's server on your Mac.", wrong_key: "Paste the key that the server shows.",
  error: "The server sent an error.", checking: "Asking the server", unknown: "Asking the server" };
function paintConn(animate = false) {
  const panel = $("#conn-panel");
  if (!panel) return;
  const status = chip.dataset.status || "unknown";
  const ready = status === "ready";
  const sec = ready ? conn.seconds : null;
  const bars = sec == null ? 0 : sec < 1 ? 5 : sec < 2 ? 4 : sec < 4 ? 3 : sec < 8 ? 2 : 1;
  panel.dataset.status = status;
  panel.classList.toggle("lit", animate);
  panel.replaceChildren(
    h("span", { class: "conn-led", "aria-hidden": "true" }),
    h("div", { class: "conn-text" },
      h("p", { class: "conn-label" }, status === "checking" ? "Checking model" : lastStatus.label || "Checking model"),
      h("p", { class: "conn-sub" }, ready ? (conn.model || lastStatus.models[0] || "First model the server lists") : CONN_HINT[status] ?? "")),
    h("div", { class: "conn-meter" },
      h("span", { class: "conn-bars", "aria-hidden": "true" }, [1, 2, 3, 4, 5].map((n) =>
        h("span", { class: n <= bars ? "on" : "", style: `--i:${n}` }, Array.from({ length: n }, () => h("i"))))),
      h("span", { class: "conn-num" }, h("span", { class: "dotnum" }, sec == null ? "--" : `${sec.toFixed(1)}s`),
        h("span", { class: "conn-sub" }, sec != null ? "Answer time" : conn.failed ? "Test failed" : ready ? "Not tested yet" : "No answer"))));
}

// Engines: the ways this Mac runs models (Dory on its llama.cpp build, Unsloth Studio, more later). Picking one loads its
// URL, key, model and role models; changes made below while it is in use stay with it. Switching waits for a model
// swap or model work to end. The list re-checks each server every few seconds while the page is open.
const ENGINE_KINDS = [["llama.cpp", "llama.cpp server (one model, started with it)"], ["unsloth", "Unsloth Studio (loads and swaps models)"], ["openai", "Other OpenAI-compatible server"]];
function engineList(onUse) {
  const wrap = h("section", { class: "engines", "aria-label": "Engines" });
  const list = h("div", { class: "engine-list", role: "list" });
  const note = h("p", { class: "engine-note", role: "status", "aria-live": "polite" });
  const form = h("form", { class: "engine-form", hidden: true });
  let data = null, timer = 0, editing = null;
  const say = (text, err = false) => { note.textContent = text; note.classList.toggle("err", err); };
  async function load() {
    clearTimeout(timer);
    if (!wrap.isConnected && data) return; // the page was left
    try { data = await api("/settings/engines"); } catch { say("Could not ask the app about the engines. Is it still running?", true); }
    if (data) draw();
    timer = setTimeout(load, data?.swap?.busy || data?.busy ? 1500 : 6000);
  }
  function draw() {
    const sw = data.swap;
    list.replaceChildren(...data.engines.map((e) => {
      const on = e.id === data.active;
      const use = h("button", { type: "button", class: on ? "btn ghost" : "btn", disabled: on || !!data.busy, title: data.busy || "",
        onclick: async () => {
          use.disabled = true; say(`Switching to ${e.name}\u2026`);
          try {
            const r = await api(`/settings/engines/${e.id}/use`, { method: "POST" });
            onUse(r.settings, r.note ? `Now using ${e.name}. ${r.note}` : `Now using ${e.name}.`);
          } catch (x) { say(x.body?.detail || "Could not switch.", true); use.disabled = false; }
        } }, on ? "In use" : "Use");
      return h("div", { class: `engine${on ? " on" : ""}`, role: "listitem", "data-status": e.status },
        h("span", { class: "conn-led", "aria-hidden": "true" }),
        h("div", { class: "engine-text" },
          h("p", { class: "engine-name" }, e.name, h("span", { class: "engine-kind" }, e.kind)),
          h("p", { class: "engine-sub" }, `${e.values.base_url} \u00b7 ${e.label}${e.loaded.length ? `: ${e.loaded.slice(0, 2).join(", ")}${e.loaded.length > 2 ? "\u2026" : ""}` : ""}`),
          e.note ? h("p", { class: "engine-sub quiet" }, e.note) : null),
        h("div", { class: "engine-acts" }, use,
          h("button", { type: "button", class: "btn ghost", onclick: () => edit(e) }, "Edit"),
          on ? null : h("button", { type: "button", class: "btn ghost", onclick: async () => {
            if (!confirm(`Remove the engine ${e.name}? Its URL, key and model names go with it.`)) return;
            try { await api(`/settings/engines/${e.id}`, { method: "DELETE" }); say(`Removed ${e.name}.`); load(); }
            catch (x) { say(x.body?.detail || "Could not remove it.", true); }
          } }, "Remove")));
    }));
    if (sw.busy) say(`Swapping ${sw.from || "nothing"} to ${sw.to}: ${sw.phase} ${Math.round((sw.fraction || 0) * 100)}%. Engines can be switched when it ends.`);
    else if (data.busy) say(data.busy);
    else if (note.textContent.startsWith("Swapping") || note.textContent === data.busy) say("");
  }
  // add or change an engine; role models and the context size are set below and in Dot's wiring while it is in use
  const f = { name: h("input", { required: true, maxlength: 40 }), kind: h("select", {}, ENGINE_KINDS.map(([v, t]) => h("option", { value: v }, t))),
    url: h("input", { type: "url", required: true, placeholder: "http://127.0.0.1:8080/v1", spellcheck: "false" }),
    key: h("input", { type: "password", autocomplete: "off", spellcheck: "false" }), model: h("input", { spellcheck: "false", placeholder: "Empty: the model the server has loaded" }) };
  const ferr = h("p", { class: "status err", role: "alert" });
  form.append(h("h3", {}), row("Name", f.name), row("Kind", f.kind), row("URL", f.url), row("API key", f.key), row("Model", f.model), ferr,
    h("div", { class: "test-row" }, h("button", { type: "submit", class: "btn" }, "Save engine"),
      h("button", { type: "button", class: "btn ghost", onclick: () => { form.hidden = true; } }, "Cancel")));
  function edit(e) {
    editing = e; form.hidden = false; ferr.textContent = "";
    form.querySelector("h3").textContent = e ? `Change ${e.name}` : "Add an engine";
    f.name.value = e?.name || ""; f.kind.value = e?.kind || "openai"; f.url.value = e?.values.base_url || ""; f.model.value = e?.values.model_name || "";
    f.key.value = ""; f.key.placeholder = e?.has_key ? "Leave empty to keep the key it has" : "If the server needs one";
    f.name.focus();
  }
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault(); ferr.textContent = "";
    const values = { ...(editing?.values || {}), base_url: f.url.value.trim(), model_name: f.model.value.trim(), api_key: f.key.value };
    try {
      await api("/settings/engines", { method: "POST", body: JSON.stringify({ ...(editing ? { id: editing.id } : {}), name: f.name.value.trim(), kind: f.kind.value, note: editing?.note || "", values }) });
      form.hidden = true; say(`Saved ${f.name.value.trim()}.`);
      if (editing?.id === data?.active) onUse(null, `Saved ${f.name.value.trim()}. It is in use, so its values are live now.`); else load();
    } catch (x) { const er = x.body?.detail?.errors; ferr.textContent = er ? Object.values(er).join(" ") : "Could not save the engine."; }
  });
  wrap.append(h("div", { class: "engine-head" }, h("h3", {}, "Engines"),
    h("button", { type: "button", class: "btn ghost", onclick: () => edit(null) }, "Add engine"),
    h("button", { type: "button", class: "btn ghost", onclick: () => load() }, "Check again")), list, note, form);
  load();
  return wrap;
}

function drawConnection(body, s, said = "") {
  conn.model = s.model_name;
  const urlStatus = h("span", { class: "status" });
  const keyStatus = h("span", { class: "status" });
  const modelStatus = h("span", { class: "status" });

  const url = h("input", { type: "url", value: s.base_url, spellcheck: "false" });
  const key = h("input", { type: "password", value: s.api_key, autocomplete: "off", spellcheck: "false" });
  const showKey = h("button", { type: "button", class: "btn ghost", onclick: () => {
    key.type = key.type === "password" ? "text" : "password";
    showKey.textContent = key.type === "password" ? "Show" : "Hide";
  } }, "Show");
  const model = h("select", {});
  const refresh = h("button", { type: "button", class: "btn ghost", onclick: () => fillModels() }, "Refresh");

  async function fillModels() {
    const st = await refreshChip();
    const names = [...new Set([...st.models, s.model_name].filter(Boolean))];
    model.replaceChildren(h("option", { value: "" }, "First model the server lists"),
      ...names.map((n) => h("option", { value: n, selected: n === s.model_name }, n)));
  }

  const onConn = (input, k, status) => input.addEventListener("change", async () => {
    if (await saveSetting(k, input.value, status)) { s[k] = input.value; fillModels(); }
  });
  onConn(url, "base_url", urlStatus);
  onConn(key, "api_key", keyStatus);
  model.addEventListener("change", async () => {
    if (await saveSetting("model_name", model.value, modelStatus)) { s.model_name = conn.model = model.value; paintConn(); }
  });

  const result = h("div", { class: "test-result", "aria-live": "polite" });
  const test = h("button", { type: "button", class: "btn", onclick: async () => {
    test.disabled = true;
    result.className = "test-result"; result.textContent = "Sending a tiny request";
    buddy.say("Asking the model to say OK", { mood: "think", sticky: true });
    try {
      const r = await api("/settings/test-connection", { method: "POST" });
      result.classList.add(r.ok ? "ok" : "err");
      Object.assign(conn, { seconds: r.ok ? r.seconds : null, failed: !r.ok });
      paintConn(r.ok);
      result.replaceChildren(...(r.ok
        ? [`Connected to ${r.model}. It answered in `, h("span", { class: "num" }, `${r.seconds} s`), "."]
        : [r.error]));
      buddy.say(r.ok ? `Connected to ${r.model}. It answered in ${r.seconds} seconds.` : r.error,
        { mood: r.ok ? "happy" : "worried" });
    } catch { result.classList.add("err"); result.textContent = "The app could not run the test."; }
    test.disabled = false;
  } }, "Test connection");

  const ctxResult = h("div", { class: "test-result", "aria-live": "polite" },
    `Your setting is ${Number(s.max_context_tokens).toLocaleString()} tokens.`);
  const ctxUse = h("button", { type: "button", class: "btn ghost", hidden: true }, "Use this");
  const ctxBtn = h("button", { type: "button", class: "btn", onclick: async () => {
    ctxBtn.disabled = true; ctxUse.hidden = true;
    ctxResult.className = "test-result"; ctxResult.textContent = "Asking the server how much it can hold";
    buddy.say("Checking the context window", { mood: "think", sticky: true });
    try {
      const r = await api("/settings/check-context", { method: "POST" });
      ctxResult.classList.add(r.ok ? "ok" : "err");
      if (!r.ok) { ctxResult.textContent = r.error; buddy.say(r.error, { mood: "worried" }); }
      else {
        const held = r.tokens.toLocaleString(), saved = r.saved.toLocaleString();
        const fits = r.tokens >= 2048 && r.tokens <= 262144;
        const trained = r.kind === "trained";
        ctxResult.textContent = trained
          ? `This model was trained for ${held} tokens. The server did not say how many it is using now. Your setting is ${saved}.`
          : r.tokens === r.saved
            ? `This model is running with ${held} tokens. Your setting matches.`
            : r.saved > r.tokens
              ? `This model is running with ${held} tokens. Your setting is ${saved}, so the model may cut the paper.`
              : `This model is running with ${held} tokens. Your setting is ${saved}.`;
        ctxUse.hidden = trained || r.tokens === r.saved || !fits;
        ctxUse.textContent = `Use ${held}`;
        ctxUse.onclick = async () => {
          ctxUse.disabled = true;
          if (await saveSetting("max_context_tokens", r.tokens, ctxResult)) {
            s.max_context_tokens = r.tokens; r.saved = r.tokens; ctxUse.hidden = true;
            ctxResult.className = "test-result ok";
            ctxResult.textContent = `Your setting is now ${held} tokens.`;
          }
          ctxUse.disabled = false;
        };
        if (!fits) ctxResult.textContent += " That is outside 2,048 to 262,144, so I left the setting as it is.";
        buddy.say(ctxResult.textContent, { mood: "happy" });
      }
    } catch { ctxResult.className = "test-result err"; ctxResult.textContent = "The app could not run the check."; }
    ctxBtn.disabled = false;
  } }, "Check context window");

  body.append(
    h("h2", {}, "Model connection"),
    h("p", { class: "lede" }, "Pick the engine that runs your models. Each keeps its own URL, key, model and role models, so switching brings them all back. Keys stay in the database on this Mac."),
    engineList(async (ns, msg) => { // switched or changed the engine in use: draw the page again with its values
      const fresh = ns || await api("/settings");
      body.replaceChildren(); drawConnection(body, fresh, msg); refreshChip();
    }),
    said ? h("p", { class: "engine-note ok", role: "status" }, said) : "", // not null: a bare append writes "null"
    h("h3", { class: "conn-now" }, "The engine in use"),
    h("div", { id: "conn-panel", class: "conn-panel", role: "group", "aria-label": "Connection status" }),
    row("Base URL", url, urlStatus),
    row("API key", key, keyStatus, showKey),
    row("Model", model, modelStatus, refresh),
    h("div", { class: "test-row" }, test, result),
    h("div", { class: "test-row" }, ctxBtn, ctxUse, ctxResult));
  paintConn();
  fillModels();
}

// ---------- start ----------
refreshChip();
route();
