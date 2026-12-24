// Colour by net: on white, ground pale green, every supply a colour of its own, everything else grey.
// Red stays free: on this page it means a problem.
import type { BoardGeom, NetRole } from "./types";

export const SUPPLY_COLORS = ["#bcbd22", "#e377c2", "#1f77b4", "#9467bd", "#ff7f0e", "#17becf", "#8c564b", "#dbdb8d", "#f7b6d2", "#aec7e8", "#c5b0d5", "#ffbb78", "#9edae5", "#c49c94"];
export const GROUND_COLORS = ["#a0d6a0", "#5fae8c", "#c9dc9a"];
export const MORE_SUPPLIES = "#7d7461"; // when the colours run out: one for all the rest, and the key says so
export const OTHER = { zone: "#d2d2d2", track: "#757575", pad: "#a9a9a9" };

export interface NetTint {
  of: Record<number, string>; // net number -> colour
  key: { name: string; colour: string; nets: number[] }[]; // for the legend, most copper first
}

const area = (ring: number[]) => {
  let a = 0;
  for (let i = 0, j = ring.length - 2; i < ring.length; j = i, i += 2) a += ring[j] * ring[i + 1] - ring[i] * ring[j + 1];
  return Math.abs(a) / 2;
};

export function netTint(g: Pick<BoardGeom, "nets" | "layers">, roles: Record<string, Pick<NetRole, "role" | "display">>): NetTint {
  const size = new Map<number, number>();
  for (const l of Object.values(g.layers)) {
    for (const z of l.zones) size.set(z.n, (size.get(z.n) ?? 0) + (z.poly.length ? area(z.poly[0]) : 0));
    for (const x of [...l.tracks, ...l.pads]) if (!size.has(x.n)) size.set(x.n, 0);
  }
  const t: NetTint = { of: {}, key: [] };
  const give = (role: string, colours: string[]) => {
    const nets = [...size.keys()].filter((n) => roles[g.nets[n]]?.role === role).sort((a, b) => size.get(b)! - size.get(a)! || a - b);
    const rest = nets.slice(colours.length);
    nets.slice(0, colours.length).forEach((n, i) => ((t.of[n] = colours[i]), t.key.push({ name: roles[g.nets[n]].display || g.nets[n], colour: colours[i], nets: [n] })));
    for (const n of rest) t.of[n] = MORE_SUPPLIES;
    if (rest.length) t.key.push({ name: `${rest.length} more`, colour: MORE_SUPPLIES, nets: rest });
  };
  give("ground", GROUND_COLORS);
  give("power", SUPPLY_COLORS);
  return t;
}
