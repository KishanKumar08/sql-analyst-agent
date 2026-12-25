// The page: pick data, ask, watch the run, inspect the evidence.
// Everything from the server is inserted as text, never as HTML.
import { chartSpec, drawChart, format, human, quoted } from "./chart.js";

const $ = (id) => document.getElementById(id);
const h = (tag, props = {}, ...kids) => {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...kids.filter((k) => k !== null && k !== undefined && k !== false));
  return e;
};

const state = { config: null, dbs: [], db: null, conversation: null, running: null, selected: null, tab: "sql", serverReady: false };
const own = { get: () => JSON.parse(sessionStorage.getItem("own") || "null"), set: (v) => (v ? sessionStorage.setItem("own", JSON.stringify(v)) : sessionStorage.removeItem("own")) };

async function api(path, options) {
  const r = await fetch(path, options);
  if (!r.ok) throw new Error(await problem(r));
  return r.json();
}
async function problem(r) {
  const body = await r.json().catch(() => null);
  if (typeof body?.detail === "string") return body.detail;
  return r.status === 422 ? "That question can't be sent. It may be too long." : `The server replied with an error (${r.status}).`;
}

// ---- data panel ------------------------------------------------------------
async function selectDb(db) {
  state.db = db;
  $("db").value = db.id;
  $("where").textContent = `${db.name} · ${db.engine}`;
  $("questions").replaceChildren(...db.questions.map((q) => h("button", { type: "button", textContent: q, onclick: () => ask(q) })));
  $("schema").replaceChildren(h("p", { className: "empty", textContent: "Reading tables…" }));
  try {
    const tables = await api(`api/databases/${encodeURIComponent(db.id)}/schema`);
    if (state.db !== db) return;
    $("schema").replaceChildren(...tables.map((t) => h("details", {},
      h("summary", {}, h("span", { textContent: t.name }), h("span", { className: "n", textContent: t.rows === null ? "" : format(t.rows, true) })),
      h("ul", {}, ...t.columns.map((c) => h("li", {}, h("span", { textContent: c.name }),
        h("span", { textContent: c.references ? `→ ${c.references}` : c.type.toLowerCase() + (c.primary_key ? ", key" : "") })))))));
  } catch (e) {
    if (state.db === db) $("schema").replaceChildren(h("p", { className: "empty", textContent: e.message }));
  }
}

function fillDbs() {
  $("db").replaceChildren(...state.dbs.map((d) => h("option", { value: d.id, textContent: d.name })));
}

function newConversation() {
  state.running?.abort();
  state.conversation = null;
  state.selected = null;
  $("thread").replaceChildren();
  $("welcome").hidden = false;
  showEvidence();
  $("q").focus();
}

async function upload(file) {
  const msg = $("upload-msg");
  msg.hidden = false;
  if (file.size > state.config.max_upload_mb * 1e6) { msg.textContent = `That file is over ${state.config.max_upload_mb} MB.`; return; }
  msg.textContent = `Uploading ${file.name}…`;
  try {
    const db = await api(`api/uploads?filename=${encodeURIComponent(file.name)}`, { method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file });
    state.dbs.push(db);
    fillDbs();
    newConversation();
    await selectDb(db);
    msg.hidden = true;
  } catch (e) { msg.textContent = `Upload failed: ${e.message}`; }
}

// ---- asking ----------------------------------------------------------------
function startTurn(question) {
  $("welcome").hidden = true;
  const status = h("div", { className: "state" }, h("span", { className: "pulse" }), h("span", { textContent: "Reading the question" }));
  const body = h("div", {});
  const node = h("section", { className: "turn" }, h("h3", { textContent: question }), status, body);
  const turn = { node, status, body, steps: [], done: null };
  $("thread").append(node);
  select(turn);
  $("scroll").scrollTop = $("scroll").scrollHeight;
  return turn;
}

const DOING = {
  thinking: () => "Thinking", tool: (s) => ({ run_sql: "Running a query", describe_table: `Looking at ${s.table}`, list_tables: "Listing tables", submit_answer: "Checking the answer" })[s.tool] || "Working",
  limit: () => "Out of budget, writing up what it has",
};
function onEvent(turn, e) {
  if (e.type === "step") {
    turn.steps.push(e);
    const text = DOING[e.kind]?.(e);
    if (text) turn.status.lastChild.textContent = text;
  } else if (e.type === "done") {
    turn.done = e;
    if (e.conversation) state.conversation = e.conversation;
    renderAnswer(turn);
  } else if (e.type === "error") throw new Error(e.message);
  if (state.selected === turn) showEvidence();
}

async function ask(question) {
  question = question.trim();
  if (!question || state.running || !state.db) return;
  if (!state.serverReady && !own.get()) { openSettings(); return; }
  $("q").value = "";
  grow();
  const turn = startTurn(question);
  const abort = (state.running = new AbortController());
  $("send").textContent = "Stop";
  try {
    const r = await fetch("api/ask", { method: "POST", signal: abort.signal, headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, database: state.db.id, conversation: state.conversation, ...own.get() }) });
    if (!r.ok) throw new Error(await problem(r));
    const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      const parts = buffer.split("\n\n");
      buffer = parts.pop();
      for (const p of parts) if (p.startsWith("data: ")) onEvent(turn, JSON.parse(p.slice(6)));
    }
    if (!turn.done) throw new Error("The connection closed before an answer arrived.");
  } catch (e) {
    const stopped = e.name === "AbortError";
    setState(turn, stopped ? "" : "bad", stopped ? "Stopped" : e.message);
  } finally {
    if (state.running === abort) { state.running = null; $("send").textContent = "Ask"; }
  }
}

async function openExample(id) {
  $("side").classList.remove("open");
  newConversation();
  try {
    const { note, events } = await api(`api/examples/${id}`);
    const { question, db, model } = events[0];
    const turn = startTurn(question);
    turn.node.prepend(h("p", { className: "notice" }, h("b", { textContent: "Recorded run. " }), `${note} (${model}, ${db})`));
    events.slice(1).forEach((e) => onEvent(turn, e));
    $("scroll").scrollTop = 0;
  } catch (e) {
    $("thread").append(h("p", { className: "notice", textContent: e.message }));
  }
}

// ---- answer ----------------------------------------------------------------
function setState(turn, kind, text) {
  turn.status.className = `state ${kind}`;
  turn.status.replaceChildren(h("span", { textContent: text }));
}

const LIMITS = { max_turns: "turn", max_tokens: "token", max_cost: "cost", max_wall_time: "time" };
function headline(o) {
  if (o.status === "failed") return ["bad", "Couldn't finish"];
  if (o.status === "partial") return ["warn", `Partial answer: it reached its ${LIMITS[o.stop_reason] || ""} limit`];
  if (!o.answerable) return ["warn", "This data can't answer that"];
  return { high: ["good", "Answered, high confidence"], medium: ["", "Answered, medium confidence"], low: ["warn", "Answered, low confidence"] }[o.confidence];
}

function renderAnswer(turn) {
  const { output: o, stats, queries, run_id } = turn.done;
  setState(turn, ...headline(o));
  const check = o.number_check;
  const kids = [h("div", { className: "answer" }, ...prose(o.answer, check))];
  const q = o.status !== "failed" && mainQuery(queries, o.answer);
  if (q) kids.push(resultView(q, o.answer));
  if (o.assumptions.length && o.status !== "failed") kids.push(h("div", { className: "assume" }, h("b", { textContent: "How it read the question" }), h("ul", {}, ...o.assumptions.map((a) => h("li", { textContent: a })))));
  kids.push(h("div", { className: "facts" }, numberFact(check, o),
    h("span", { textContent: `${stats.elapsed_s.toFixed(1)}s` }),
    h("span", { textContent: `${stats.turns} model ${stats.turns === 1 ? "call" : "calls"}` }),
    h("span", { textContent: stats.price_known ? `$${stats.cost_usd.toFixed(4)}` : "cost unknown" }),
    h("button", { className: "link", type: "button", textContent: "See evidence", onclick: () => { select(turn); $("evidence").classList.add("open"); } }),
    run_id && h("a", { href: `api/runs/${run_id}/trace`, textContent: "Download trace", className: "link" })));
  turn.body.replaceChildren(...kids);
}

// The query to show: the one whose values the answer quotes most, later ones
// winning ties (the last query is usually the final one), charts over tables.
function mainQuery(queries, answer) {
  let best = null, top = -1;
  for (const q of queries) {
    if (q.rows.length < 2) continue;
    const score = quoted(q.rows.flat(), answer) + (chartSpec(q) ? 0.5 : 0);
    if (score >= top) { best = q; top = score; }
  }
  return best;
}

function numberFact(c, o) {
  if (!c || !o.answerable || o.status === "failed") return null;
  const total = c.matched.length + c.calculated.length + c.unmatched.length;
  if (!total) return null;
  if (c.unmatched.length) return h("span", { className: "no", textContent: `✗ ${c.unmatched.length} of ${total} numbers not found in the results` });
  const calc = c.calculated.length ? `, ${c.calculated.length} calculated from them` : "";
  return h("span", { className: "ok", textContent: `✓ ${c.matched.length} of ${total} numbers match the results${calc}` });
}

// Plain text with the little markdown models use: paragraphs, lists, **bold**.
function prose(text, check) {
  const out = [];
  let list = null;
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    const item = line.match(/^(?:[-*•]|\d{1,2}[.)])\s+(.*)/);
    if (!line) list = null;
    else if (item) {
      if (!list) out.push((list = h("ul")));
      list.append(h("li", {}, ...inline(item[1], check)));
    } else { list = null; out.push(h("p", {}, ...inline(line, check))); }
  }
  return out;
}
function inline(text, check) {
  return text.split(/(\*\*[^*]+\*\*)/).flatMap((part) => (/^\*\*.+\*\*$/.test(part) ? [h("b", {}, ...markNumbers(part.slice(2, -2), check))] : markNumbers(part, check)));
}
function markNumbers(text, check) {
  const marks = [...(check?.unmatched || []).map((n) => [n, "num-bad", "Not found in any query result"]),
    ...(check?.calculated || []).map((n) => [n, "num-calc", "Calculated from the query results"])].filter(([n]) => n);
  if (!marks.length) return [text];
  const escape = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const re = new RegExp(`(?<![\\d.,])(${marks.map(([n]) => escape(n)).sort((a, b) => b.length - a.length).join("|")})(?![\\d]|[.,]\\d)`);
  return text.split(new RegExp(re, "g")).map((p) => {
    const m = marks.find(([n]) => n === p);
    return m ? h("span", { className: m[1], title: m[2], textContent: p }) : p;
  });
}

function table(q) {
  const right = q.columns.map((_, i) => q.rows.some((r) => typeof r[i] === "number"));
  const cell = (v, i) => (v === null ? h("td", { className: "null", textContent: "empty" })
    : h("td", { className: right[i] ? "r" : "", title: String(v), textContent: typeof v === "number" && !/id$|year|yr/i.test(q.columns[i]) ? format(v) : String(v) }));
  return h("div", { className: "table-wrap", tabIndex: 0 }, h("table", {},
    h("thead", {}, h("tr", {}, ...q.columns.map((c, i) => h("th", { className: right[i] ? "r" : "", textContent: c })))),
    h("tbody", {}, ...q.rows.map((r) => h("tr", {}, ...r.map(cell))))));
}

function resultView(q, answer) {
  const spec = chartSpec(q, answer);
  let measure = spec?.measures[0], mode = spec ? "chart" : "table";
  const body = h("div"), title = h("span", { className: "title" });
  const pick = spec?.measures.length > 1 && h("select", { ariaLabel: "Measure", onchange: () => { measure = spec.measures[pick.value]; draw(); } },
    ...spec.measures.map((m, i) => h("option", { value: i, textContent: human(m.name) })));
  const toggle = (name) => h("button", { type: "button", className: "quiet", textContent: name === "chart" ? "Chart" : "Table", onclick: () => { mode = name; draw(); } });
  const buttons = spec ? { chart: toggle("chart"), table: toggle("table") } : {};
  function draw() {
    title.textContent = mode === "chart" ? `${human(measure.name)} by ${human(q.columns[spec.label])}` : `${q.rows.length} rows${q.truncated ? " (more were cut off)" : ""}`;
    if (pick) pick.hidden = mode !== "chart";
    for (const [k, b] of Object.entries(buttons)) b.ariaPressed = String(k === mode);
    body.replaceChildren(mode === "chart" ? drawChart(q, spec, measure, $("thread").clientWidth) : table(q));
  }
  let width = innerWidth;
  addEventListener("resize", () => { if (node.isConnected && mode === "chart" && innerWidth !== width) { width = innerWidth; draw(); } });
  const node = h("div", { className: "result" }, h("div", { className: "result-bar" }, title, pick, ...Object.values(buttons),
    h("button", { type: "button", className: "quiet", textContent: "Save CSV", onclick: () => saveCsv(q) })), body);
  draw();
  return node;
}

function saveCsv(q) {
  // A leading = + - @ would run as a formula in Excel, so text cells get a quote mark.
  const cell = (v) => { let s = v === null ? "" : String(v); if (typeof v === "string" && /^[=+\-@\t]/.test(s)) s = `'${s}`; return /[",\n\r]/.test(s) ? `"${s.replaceAll('"', '""')}"` : s; };
  const csv = [q.columns, ...q.rows].map((r) => r.map(cell).join(",")).join("\r\n");
  const url = URL.createObjectURL(new Blob(["\ufeff", csv], { type: "text/csv" }));
  h("a", { href: url, download: "result.csv" }).click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ---- evidence panel --------------------------------------------------------
function select(turn) { state.selected = turn; showEvidence(); }

const SQL = /('(?:[^']|'')*')|(--[^\n]*|\/\*[\s\S]*?\*\/)|\b(select|from|where|join|left|right|inner|outer|full|cross|on|using|group|by|order|having|limit|offset|as|and|or|not|in|is|null|case|when|then|else|end|with|recursive|union|all|distinct|over|partition|desc|asc|between|like|exists|cast|values)\b/gi;
function sqlBlock(sql) {
  const pre = h("pre");
  let at = 0;
  for (const m of sql.matchAll(SQL)) {
    pre.append(sql.slice(at, m.index), h("span", { className: m[1] ? "s" : m[2] ? "c" : "k", textContent: m[0] }));
    at = m.index + m[0].length;
  }
  pre.append(sql.slice(at));
  return pre;
}
const seconds = (ms) => (ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)}s`);

function showEvidence() {
  for (const t of ["sql", "steps"]) $(`tab-${t}`).ariaSelected = String(state.tab === t);
  const turn = state.selected, body = $("ev-body");
  if (!turn) return body.replaceChildren(h("p", { className: "empty", textContent: "The queries behind each answer show up here." }));
  if (state.tab === "steps") return body.replaceChildren(stepList(turn.steps));
  const queries = turn.done?.queries || [];
  if (!queries.length) return body.replaceChildren(h("p", { className: "empty", textContent: turn.done ? "This answer didn't use any queries." : "Queries appear when the answer is ready. Steps shows them live." }));
  body.replaceChildren(...queries.map((q, i) => {
    const copy = h("button", { type: "button", className: "quiet", textContent: "Copy", onclick: async () => {
      await navigator.clipboard.writeText(q.sql).then(() => (copy.textContent = "Copied"), () => (copy.textContent = "Copy failed"));
      setTimeout(() => (copy.textContent = "Copy"), 1500);
    } });
    return h("div", { className: "query" }, h("div", { className: "query-head" },
      h("span", { textContent: `Query ${i + 1}: ${q.row_count}${q.truncated ? "+" : ""} ${q.row_count === 1 ? "row" : "rows"}, ${seconds(q.elapsed_ms)}` }), copy), sqlBlock(q.sql));
  }));
}

function stepList(steps) {
  const results = new Map(steps.filter((s) => s.kind === "result").map((s) => [s.id, s]));
  const rows = steps.flatMap((s) => {
    if (s.kind === "model") return [h("li", {}, h("div", { textContent: `Model call ${s.turn}` }), h("div", { className: "meta", textContent: `${seconds(s.ms)}, ${format(s.tokens)} tokens${s.cached ? ` (${format(s.cached)} cached)` : ""}${s.retries ? `, ${s.retries} retries` : ""}` }))];
    if (s.kind === "limit") return [h("li", { className: "err", textContent: `Reached its ${LIMITS[s.reason] || s.reason} limit` })];
    if (s.kind === "compaction") return [h("li", { textContent: `Shortened ${s.count} older results to save tokens` })];
    if (s.kind !== "tool") return [];
    const r = results.get(s.id);
    const title = { run_sql: "Ran a query", describe_table: `Looked at ${s.table}`, list_tables: "Listed the tables", submit_answer: r?.ok === false ? "Answer sent back" : "Submitted the answer" }[s.tool] || s.tool;
    return [h("li", { className: r?.ok === false ? "err" : "" }, h("div", { textContent: title }), s.sql && sqlBlock(s.sql),
      r?.ok === false && h("div", { className: "problem", textContent: r.error }),
      r?.ok && s.sql && h("div", { className: "meta", textContent: `${r.rows} ${r.rows === 1 ? "row" : "rows"}, ${seconds(r.ms)}` }))];
  });
  return rows.length ? h("ol", { className: "steps" }, ...rows) : h("p", { className: "empty", textContent: "Waiting for the first step…" });
}

// ---- settings --------------------------------------------------------------
const NAMES = { azure: "Azure OpenAI", openai: "OpenAI", anthropic: "Anthropic", compatible: "local or custom server" };
function openSettings() {
  const mine = own.get(), c = state.config;
  $("server-model").textContent = c.ready ? `This server is set up with ${c.model} (${NAMES[c.provider]}).` : "This server has no model set up. Add your own key to ask questions.";
  $("provider").replaceChildren(...(c.ready ? [h("option", { value: "", textContent: "The server's model" })] : []),
    ...Object.keys(c.own_key_providers).map((p) => h("option", { value: p, textContent: `My ${NAMES[p]} key` })));
  $("provider").value = mine?.provider || (c.ready ? "" : "openai");
  $("key").value = mine?.api_key || "";
  syncSettings(mine?.model);
  $("settings").showModal();
}
function syncSettings(model) {
  const p = $("provider").value;
  $("own").hidden = !p;
  $("key").required = !!p;
  if (p) $("model").value = model || state.config.own_key_providers[p];
}
function saveSettings() {
  const provider = $("provider").value;
  own.set(provider ? { provider, api_key: $("key").value.trim(), model: $("model").value.trim() } : null);
  showModel();
}
function showModel() {
  const mine = own.get();
  $("settings-btn").textContent = mine ? mine.model : state.serverReady ? state.config.model : "Add API key";
  $("no-key").hidden = state.serverReady || !!mine;
}

// ---- wiring ----------------------------------------------------------------
function grow() { const q = $("q"); q.style.height = "auto"; q.style.height = `${q.scrollHeight + 2}px`; }
$("ask").onsubmit = (e) => { e.preventDefault(); if (state.running) state.running.abort(); else ask($("q").value); };
$("q").oninput = grow;
$("q").onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!state.running) ask($("q").value); } };
$("db").onchange = () => { newConversation(); selectDb(state.dbs.find((d) => d.id === $("db").value)); };
$("new").onclick = newConversation;
$("upload-btn").onclick = () => $("upload").click();
$("upload").onchange = () => { const f = $("upload").files[0]; if (f) upload(f); $("upload").value = ""; };
$("settings-btn").onclick = $("no-key-btn").onclick = openSettings;
$("provider").onchange = () => syncSettings();
$("settings").onclose = () => { if ($("settings").returnValue === "save") saveSettings(); };
$("menu").onclick = () => { $("menu").ariaExpanded = String($("side").classList.toggle("open")); };
$("ev-close").onclick = () => $("evidence").classList.remove("open");
for (const t of ["sql", "steps"]) $(`tab-${t}`).onclick = () => { state.tab = t; showEvidence(); };
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { $("evidence").classList.remove("open"); $("side").classList.remove("open"); } });

try {
  const [config, dbs, examples] = await Promise.all([api("api/config"), api("api/databases"), api("api/examples")]);
  Object.assign(state, { config, dbs, serverReady: config.ready });
  $("upload-btn").hidden = !config.uploads;
  $("examples").replaceChildren(...examples.map((x) => h("button", { type: "button", textContent: x.title, onclick: () => openExample(x.id) })));
  fillDbs();
  showModel();
  showEvidence();
  if (dbs.length) await selectDb(dbs[0]);
} catch (e) {
  $("welcome").append(h("p", { className: "notice", textContent: `Could not load the app: ${e.message}` }));
}
