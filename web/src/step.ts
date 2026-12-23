// The one next step of a hot loop over its limit: a box with the server's sentence, the loop before and after at the
// same scale, and at most one way on. The same box stands on a finding's card and on the loop screen.
import { LARGER, LOOP, WARN, type Parts } from "./loopdraw";
import type { CapOffer } from "./caps";
import type { Loop, LoopMove, Need, Step, XY } from "./types";

export interface StepHost {
  esc: (s: string) => string;
  /** ``said``: what the box says already. The controls for adding a capacitor to a loop you confirmed, and the place that was found. */
  capacitor: (need: Need, said?: string) => { html: string; offer: CapOffer | null; done?: boolean }; // done: it is on the board, and the findings follow
}

const HALF: Record<string, number> = { "0201": 0.3, "0402": 0.48, "0603": 0.78, "0805": 0.95, "1206": 1.48, "1210": 1.48, "1812": 2.1 }; // middle to pad
export const halfPitch = (footprint: string) => HALF[/(?<!\d)(0201|0402|0603|0805|1206|1210|1812)(?!\d)/.exec(footprint)?.[1] ?? ""] ?? 0.95;
const FIX = "#46e08a";

/** ``where``: the card opens the loop screen; the screen shows it on the board and has its own "Confirm" button. */
export function stepBox(host: StepHost, s: Step, l: Loop | null, parts: Parts | null, where: "card" | "screen", more = ""): string {
  const { esc } = host, volts = (n: string) => /\bvoltage\b|\d ?V\b/.test(n);
  const notes = [...(s.notes ?? [])].sort((a, b) => Number(volts(b)) - Number(volts(a))); // the voltage first
  const text = `<div class="steptext">${esc(s.text)}</div>${notes.length ? `<div class="stepnotes small">${notes.map((n) => `<div>${esc(n.slice(0, 1).toUpperCase() + n.slice(1))}</div>`).join("")}</div>` : ""}`;
  if (s.kind === "none") return `<div class="nextno ${/^(mains|high)$/.test(s.why?.code ?? "") ? "danger" : ""}"><span class="label">Next step</span>${text}${more}</div>`;
  const confirm = s.confirm_first && where === "card" ? `<div class="capacts"><button class="btn sm primary" data-act="loop">Confirm the path</button></div>` : "";
  const cap = !s.confirm_first && s.kind === "add_capacitor" && s.need ? host.capacitor(s.need, [s.text, ...notes].join(" ")) : null;
  const move = s.move && !s.confirm_first
    ? `<div class="capacts"><button class="btn sm" ${where === "card" ? `data-act="loopmove"` : `data-l="suggested"`}>${where === "card" ? "Move it on the loop screen" : "Move it in the picture"}</button></div>` : "";
  return `<div class="fix nextstep ${s.confirm_first ? "plain" : ""}"><span class="label">Next step</span>${text}${l && parts && !cap?.done ? picture(esc, s, l, parts, cap?.offer ?? null) : ""}${move}${confirm}${cap?.html ?? ""}${more}</div>`;
}

interface Way { pts: XY[]; gaps: boolean[] }

const around = (steps: Loop["steps"], pts: XY[], gapRef: string | null): Way => ({ pts, gaps: steps.map((a, i) => !!gapRef && (a.ref === gapRef) !== (steps[(i + 1) % steps.length].ref === gapRef)) });

/** The path with a capacitor at this place instead of the one it has now, or of none. */
export function withCapacitor(l: Loop, need: Need, at: XY, angle: number, half: number): XY[] | null {
  const old = l.missing ? l.nearest?.ref : l.cap, n = l.steps.length;
  if (!n) return null;
  let from = l.steps.findIndex((s, i) => s.ref === old && l.steps[(i + 1) % n].ref !== old) + 1; // the first step after the old one
  if (!from) from = Math.max(0, l.steps.findIndex((s) => s.ref === need.near?.supply.ref && s.pin === need.near.supply.number));
  const way = l.steps.map((_, i) => l.steps[(from + i) % n]).filter((s) => s.ref !== old).map((s) => s.at);
  if (way.length < 2) return null;
  const a = (angle * Math.PI) / 180, d: XY = [Math.cos(a) * half, -Math.sin(a) * half];
  const p: XY = [at[0] + d[0], at[1] + d[1]], q: XY = [at[0] - d[0], at[1] - d[1]];
  const far = (x: XY, y: XY) => Math.hypot(x[0] - y[0], x[1] - y[1]), end = way[way.length - 1];
  return far(end, p) + far(q, way[0]) <= far(end, q) + far(p, way[0]) ? [...way, p, q] : [...way, q, p];
}

export const moveOf = (s: Step | null): LoopMove | null => (s?.move ? { ref: s.move.ref, dx: s.move.dx, dy: s.move.dy, turn: s.move.turn ?? 0 } : null);
export const capBox = (at: XY, angle: number, half: number): XY[] => {
  const a = (angle * Math.PI) / 180, w = half * 1.6, h = half * 0.75;
  return ([[-w, -h], [w, -h], [w, h], [-w, h]] as XY[]).map(([x, y]) => [at[0] + x * Math.cos(a) + y * Math.sin(a), at[1] - x * Math.sin(a) + y * Math.cos(a)]);
};
const num = (v: number) => (v >= 100 ? v.toFixed(0) : String(Math.round(v * 10) / 10));

/** Two small pictures of the same piece of the board. */
function picture(esc: (s: string) => string, s: Step, l: Loop, parts: Parts, offer: CapOffer | null): string {
  if (l.steps.length < 3) return "";
  const move = moveOf(s), need = s.need;
  const before = around(l.steps, l.steps.map((x) => x.at), l.missing ? (l.nearest?.ref ?? null) : null);
  let after: Way | null = null, now = "", then = "", box: XY[] = [], name = "", sub = "";
  if (move && s.move) {
    after = around(l.steps, l.steps.map((x) => (x.ref === move.ref ? parts.moved(x.ref, x.at, move) : x.at)), null);
    box = parts.box(move.ref, move);
    name = move.ref;
    [now, then] = [`${num(s.move.before)} ${s.move.unit}`, `${num(s.move.after)} ${s.move.unit}`];
    sub = s.move.metric;
  } else if (need && offer) { // before the search there is no place to draw
    const { at, angle, half = 0.95 } = offer;
    const pts = withCapacitor(l, need, at, angle, half);
    if (pts) after = { pts, gaps: pts.map(() => false) };
    box = capBox(at, angle, half);
    name = "new";
    const was = offer.loop?.before.whole ?? need.today?.length;
    now = was == null ? `no ${l.missing ?? "input"} capacitor near` : `${was.toFixed(0)} mm`; // rounded as in the text
    then = offer.loop?.after.whole != null ? `${offer.loop.after.whole.toFixed(0)} mm` : "";
    sub = `round the loop, straight between pads${offer.loop?.after.via_mm || offer.loop?.before.via_mm ? ", with the way through the board" : ""}`;
  }
  if (!after) return "";
  const old = move ? parts.box(move.ref) : parts.box(l.cap ?? l.nearest?.ref ?? "");
  const all = [...before.pts, ...after.pts, ...box, ...old];
  const xs = all.map((p) => p[0]), ys = all.map((p) => p[1]);
  const cx = (Math.min(...xs) + Math.max(...xs)) / 2, cy = (Math.min(...ys) + Math.max(...ys)) / 2, ratio = 1.3;
  const w = Math.max(4, (Math.max(...xs) - Math.min(...xs)) * 1.2, (Math.max(...ys) - Math.min(...ys)) * 1.3 * ratio), h = w / ratio;
  const x0 = cx - w / 2, y0 = cy - h / 2, f = (v: number) => v.toFixed(3), pt = (p: XY) => `${f(p[0])},${f(p[1])}`;
  const poly = (pts: XY[], style: string) => (pts.length ? `<polygon points="${pts.map(pt).join(" ")}" ${style}/>` : "");
  const refs = [...new Set(l.steps.map((x) => x.ref))].filter((r) => r !== (move?.ref ?? l.cap ?? l.nearest?.ref));
  const ground = refs.map((r) => poly(parts.box(r), `class="sp"`)).join("");
  const label = (p: XY[], t: string, col: string) => {
    if (!p.length || !t) return "";
    const px = p.map((q) => q[0]), left = (Math.min(...px) + Math.max(...px)) / 2, top = Math.min(...p.map((q) => q[1])), up = top - h * 0.03 > y0 + h * 0.1;
    const side = left < x0 + w * 0.25 ? "start" : left > x0 + w * 0.75 ? "end" : "middle", x = side === "start" ? Math.min(...px) : side === "end" ? Math.max(...px) : left;
    return `<text x="${f(x)}" y="${f(up ? top - h * 0.03 : Math.max(...p.map((q) => q[1])) + h * 0.1)}" text-anchor="${side}" font-size="${f(h * 0.09)}" fill="${col}">${esc(t)}</text>`;
  };
  const bar = [50, 20, 10, 5, 2, 1, 0.5].find((b) => b <= w * 0.35) ?? 0.5;
  const scale = `<path d="M${f(x0 + w * 0.04)} ${f(y0 + h * 0.95)}h${bar}" class="sb"/><text x="${f(x0 + w * 0.04 + bar + w * 0.02)}" y="${f(y0 + h * 0.97)}" font-size="${f(h * 0.075)}" fill="#8c96a3">${bar} mm</text>`;
  const draw = (way: Way, extra: string, cap: string, alt: string) => `<figure><svg viewBox="${f(x0)} ${f(y0)} ${f(w)} ${f(h)}" role="img" aria-label="${esc(alt)}">${ground}${way.gaps.some(Boolean) ? "" : poly(way.pts, `fill="${LOOP}" fill-opacity="0.13" stroke="none"`)}
    ${way.pts.map((p, i) => `<path d="M${pt(p)}L${pt(way.pts[(i + 1) % way.pts.length])}" class="sw1" stroke="${way.gaps[i] ? WARN : LOOP}" ${way.gaps[i] ? `stroke-dasharray="2 5"` : ""}/>`).join("")}${extra}${scale}</svg><figcaption>${cap}</figcaption></figure>`;
  return `<div class="steppics">${draw(before, poly(old, `class="so"`) + label(old, move?.ref ?? l.cap ?? l.nearest?.ref ?? "", LARGER), `<span class="muted">Now</span> <b>${esc(now)}</b>`, `The loop now: ${now}`)}${draw(after, poly(box, `class="sn" stroke="${FIX}"`) + label(box, name, FIX), `<span class="muted">Then</span> <b>${esc(then)}</b>`, `The loop then: ${then}`)}</div>
    <div class="small muted">${esc(sub[0].toUpperCase() + sub.slice(1))}. Both at the same scale.${!move && need?.best && offer?.loop?.after.whole != null && offer.loop.after.whole - need.best.length > 1.5 ? ` At this place it is ${offer.loop.after.whole.toFixed(0)} mm; the text above names the best possible.` : ""}</div>`;
}
