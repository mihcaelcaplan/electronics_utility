import type { Preview } from "./types";

/** What the plan would be at ``mm``, told from the list that came with it. */
export interface Score {
  vias: { at: [number, number]; size: number; drill: number }[];
  farthest: number; // mm, with this fix alone
  left: number; // with the other proposed fixes as well
  area: number; // mm² still farther from a via than the rule of thumb
}

/** Each via has the distance it was needed for, and those come from the farthest down: a looser density takes the first of them. */
export function scoreAt(p: Preview, mm: number): Score {
  const d = p.density!, size = p.vias[0].size, drill = p.vias[0].drill;
  const n = d.steps.filter((s) => s[2] > mm).length, at = d.steps[n - 1];
  if (mm !== d.mm) return { vias: d.steps.slice(0, n).map((s) => ({ at: [s[0], s[1]], size, drill })), farthest: at[3], left: at[4], area: at[5] };
  // the plan itself, which KiCad's check may have left with fewer
  const [a, b] = p.unit === "mm" ? [p.after, p.also!.after] : [p.also!.after, p.after];
  return { vias: p.vias, farthest: a, left: p.vias.length === n ? at[4] : a, area: b };
}

const mmText = (v: number) => `${+v.toFixed(2)} mm`;

export function scoreHtml(p: Preview, mm: number): string {
  const s = scoreAt(p, mm);
  const why = s.farthest <= mm ? "" : s.left > mm ? " (where no via fits)" : " (without the vias of the other proposed fixes)";
  return `<div>No overlapping ground farther than <b>${mmText(mm)}</b> from a via${s.left > mm ? ", where one fits" : ""}</div>
    <div class="dscore"><span><b>${s.vias.length}</b> via${s.vias.length === 1 ? "" : "s"}</span><span>farthest spot <b>${s.farthest.toFixed(1)} mm</b>${why}</span><span><b>${s.area}</b> mm² beyond ${mmText(p.density!.rule)}</span></div>`;
}

/** The slider for one fix, at ``mm``; "" if there is nothing to choose. */
export function densityHtml(p: Preview, mm: number, busy: boolean): string {
  const d = p.density;
  if (!d || !p.vias.length || d.floor >= d.rule || !d.steps.length) return "";
  const moved = mm !== d.mm, other = d.shown != null && d.shown !== p.vias.length;
  return `<div class="density">
      <label class="small muted" for="densityIn">How dense</label>
      <input id="densityIn" type="range" min="0" max="${d.rule - d.floor}" step="0.25" value="${d.rule - mm}" aria-valuetext="at most ${mmText(mm)} to a via" ${busy ? "disabled" : ""} />
      <div class="dends small muted"><span>${mmText(d.rule)}, the rule of thumb</span><span>${mmText(d.floor)}</span></div>
      <div id="densityScore">${scoreHtml(p, mm)}</div>
      <div class="muted small">The check asks for ${mmText(d.rule)} and no more. Anything denser is up to you, not something this board was found to need.</div>
      ${!moved && other ? `<div class="small warn-text">${d.shown} vias were shown when you chose this, ${p.vias.length} are planned now: KiCad's check turned some spots down, or the board has changed since.</div>` : ""}
      ${moved ? `<div class="capacts"><button class="btn primary" data-act="density" ${busy ? "disabled" : ""}>${busy ? "Planning…" : "Plan it this dense"}</button><button class="btn" data-act="density-back" ${busy ? "disabled" : ""}>Back to ${mmText(d.mm)}</button></div>
      <div class="muted small">KiCad checks the new vias then. Spots it turns down are moved or left out, so the number can still change.</div>` : ""}
    </div>`;
}
