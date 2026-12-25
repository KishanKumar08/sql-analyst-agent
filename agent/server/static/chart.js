// Decides whether a query result is worth a chart, and draws it as SVG.
// One measure at a time, one hue. The table is always one click away.

const NS = "http://www.w3.org/2000/svg";
const MAX_BARS = 15;
const isNum = (v) => typeof v === "number" && Number.isFinite(v);
const isId = (name) => /(^|[_\s])id$|[a-z]Id$|^id$/.test(name);

function isTime(name, values) {
  if (values.every((v) => isNum(v) && Number.isInteger(v) && v >= 1900 && v <= 2100)) return /year|yr/i.test(name);
  return values.every((v) => typeof v === "string" && /^\d{4}(-(\d{2}|Q[1-4]))?(-\d{2})?( ?Q[1-4])?$/.test(v));
}

// Which returned values does the answer quote? Used to pick the query, and the
// column, that the answer is really about.
export function quoted(values, answer) {
  const money = (v) => v.toLocaleString("en", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const found = values.filter((v) => (typeof v === "number"
    ? Math.abs(v) >= 10 && [String(v), format(v), money(v)].some((s) => answer.includes(s))
    : v && v.length > 2 && answer.includes(v)));
  return new Set(found).size;
}

export function chartSpec(q, answer = "") {
  if (!q || q.rows.length < 2 || q.rows.length > 60) return null;
  const col = (i) => q.rows.map((r) => r[i]);
  const time = q.columns.findIndex((c, i) => isTime(c, col(i)));
  const label = time >= 0 ? time : q.columns.findIndex((_, i) => col(i).every((v) => typeof v === "string"));
  if (label < 0) return null;
  const labels = col(label);
  if (new Set(labels).size !== labels.length) return null; // several rows per label: a table is clearer
  const measures = q.columns
    .map((name, i) => ({ name, i }))
    .filter(({ name, i }) => i !== label && !isId(name) && !isTime(name, col(i))
      && col(i).every((v) => v === null || isNum(v)) && new Set(col(i)).size > 1);
  // Lead with the column the answer quotes most, then the one the rows are sorted by.
  const sorted = (m) => { const v = col(m.i); return v.every((x, i) => !i || x <= v[i - 1]) || v.every((x, i) => !i || x >= v[i - 1]); };
  const big = (m) => new Set(col(m.i).filter((v) => Math.abs(v) >= 10));
  const score = (m) => quoted([...big(m)], answer) / (big(m).size || 1) + (time < 0 && sorted(m) ? 0.1 : 0);
  measures.sort((a, b) => score(b) - score(a));
  return measures.length ? { kind: time >= 0 && labels.length > 2 ? "line" : "bar", label, measures } : null;
}

export function format(v, compact = false) {
  if (!isNum(v)) return String(v);
  if (compact && Math.abs(v) >= 10000) return new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 }).format(v);
  return v.toLocaleString("en", { maximumFractionDigits: Math.abs(v) < 1 ? 4 : 2 });
}
export const human = (name) => name.replace(/_/g, " ").replace(/([a-z])([A-Z])/g, "$1 $2").trim();

function el(tag, attrs, parent, text) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (text !== undefined) e.textContent = text;
  parent?.append(e);
  return e;
}
const clip = (s, n) => (s.length > n ? s.slice(0, n - 1) + "…" : s);

function ticks(min, max, count = 4) {
  const raw = (max - min) / count || 1;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
  const out = [];
  for (let t = Math.floor(min / step) * step; t < max + step * 0.999; t += step) out.push(+t.toFixed(10));
  return out;
}

const tip = document.getElementById("tip");
function showTip(x, y, label, name, value) {
  tip.replaceChildren();
  const b = document.createElement("b");
  b.textContent = format(value);
  tip.append(b, `${label} · ${human(name)}`);
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  tip.style.left = `${Math.max(8, Math.min(x + 12, innerWidth - r.width - 8))}px`;
  tip.style.top = `${Math.max(8, y - r.height - 10)}px`;
}
const hideTip = () => { tip.hidden = true; };

export function drawChart(q, spec, measure, width) {
  const W = Math.max(280, Math.round(width) || 680);
  const points = q.rows.map((r) => ({ label: String(r[spec.label]), value: r[measure.i] })).filter((p) => p.value !== null);
  return spec.kind === "line" ? line(points, measure.name, W) : bars(points, measure.name, W);
}

function bars(all, name, W) {
  const points = all.slice(0, MAX_BARS);
  const row = 30, left = Math.min(190, W * 0.34), right = 72, H = points.length * row + 4;
  const svg = el("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `Bar chart of ${human(name)}` });
  const min = Math.min(0, ...points.map((p) => p.value)), max = Math.max(0, ...points.map((p) => p.value));
  const x = (v) => left + ((v - min) / (max - min || 1)) * (W - left - right);
  points.forEach((p, i) => {
    const y = i * row + 5, h = 20, x0 = x(0), x1 = x(p.value);
    el("text", { x: left - 10, y: y + 14, "text-anchor": "end" }, svg, clip(p.label, Math.floor((left - 10) / 6.4)));
    const hit = el("rect", { class: "hit", x: 0, y: y - 5, width: W, height: row, tabindex: 0, "aria-label": `${p.label}: ${format(p.value)}` }, svg);
    const w = Math.abs(x1 - x0), r = Math.min(4, w), s = Math.sign(p.value) || 1;
    el("path", { class: "bar", "pointer-events": "none",
      d: `M${x0} ${y}H${x1 - s * r}Q${x1} ${y} ${x1} ${y + r}V${y + h - r}Q${x1} ${y + h} ${x1 - s * r} ${y + h}H${x0}Z` }, svg);
    el("text", { class: "val", "pointer-events": "none", x: Math.max(x0, x1) + 8, y: y + 14 }, svg, format(p.value, true));
    hit.addEventListener("pointermove", (e) => showTip(e.clientX, e.clientY, p.label, name, p.value));
    hit.addEventListener("focus", () => { const b = hit.getBoundingClientRect(); showTip(b.x + b.width / 2, b.y, p.label, name, p.value); });
    hit.addEventListener("pointerleave", hideTip);
    hit.addEventListener("blur", hideTip);
  });
  el("line", { class: "grid", x1: x(0), x2: x(0), y1: 0, y2: H }, svg);
  const box = document.createElement("div");
  box.append(svg);
  if (all.length > MAX_BARS) {
    const note = document.createElement("p");
    note.className = "small";
    note.textContent = `Showing the first ${MAX_BARS} of ${all.length} rows. The table has them all.`;
    box.append(note);
  }
  return box;
}

function line(points, name, W) {
  points = [...points].sort((a, b) => (a.label < b.label ? -1 : 1));
  const H = 260, L = 48, R = 52, T = 14, B = 28;
  const svg = el("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, role: "img", tabindex: 0, "aria-label": `Line chart of ${human(name)}. Use the arrow keys to read values.` });
  const vals = points.map((p) => p.value);
  // A line shows change, so its axis need not start at zero; the ticks say where it does.
  const lo = Math.min(...vals), hi = Math.max(...vals);
  const ts = ticks(lo >= 0 && lo < (hi - lo) * 1.5 ? 0 : lo, hi);
  const y = (v) => T + (1 - (v - ts[0]) / (ts.at(-1) - ts[0])) * (H - T - B);
  const x = (i) => L + (i / (points.length - 1)) * (W - L - R);
  for (const t of ts) {
    el("line", { class: "grid", x1: L, x2: W - R, y1: y(t), y2: y(t) }, svg);
    el("text", { x: L - 8, y: y(t) + 4, "text-anchor": "end" }, svg, format(t, true));
  }
  const every = Math.ceil(points.length / Math.max(2, Math.floor((W - L - R) / 80)));
  points.forEach((p, i) => { if (i % every === 0) el("text", { x: x(i), y: H - 8, "text-anchor": "middle" }, svg, p.label); });
  el("path", { class: "line", d: points.map((p, i) => `${i ? "L" : "M"}${x(i)} ${y(p.value)}`).join("") }, svg);
  const cross = el("line", { class: "cross", y1: T, y2: H - B, visibility: "hidden" }, svg);
  const end = points.length - 1;
  el("text", { class: "val", x: x(end) + 9, y: y(vals[end]) + 4 }, svg, format(vals[end], true));
  const dot = el("circle", { class: "dot", r: 5, cx: x(end), cy: y(vals[end]) }, svg);
  let at = end;
  const select = (i, cx, cy) => {
    at = Math.max(0, Math.min(end, i));
    dot.setAttribute("cx", x(at)); dot.setAttribute("cy", y(vals[at]));
    cross.setAttribute("x1", x(at)); cross.setAttribute("x2", x(at)); cross.setAttribute("visibility", "visible");
    const b = svg.getBoundingClientRect(), k = b.width / W;
    showTip(cx ?? b.x + x(at) * k, cy ?? b.y + y(vals[at]) * k, points[at].label, name, vals[at]);
  };
  const reset = () => { hideTip(); cross.setAttribute("visibility", "hidden"); dot.setAttribute("cx", x(end)); dot.setAttribute("cy", y(vals[end])); };
  svg.addEventListener("pointermove", (e) => {
    const b = svg.getBoundingClientRect();
    select(Math.round((((e.clientX - b.x) / b.width) * W - L) / (W - L - R) * end), e.clientX, e.clientY);
  });
  svg.addEventListener("pointerleave", reset);
  svg.addEventListener("blur", reset);
  svg.addEventListener("keydown", (e) => {
    if (e.key === "ArrowLeft") select(at - 1); else if (e.key === "ArrowRight") select(at + 1); else return;
    e.preventDefault();
  });
  return svg;
}
