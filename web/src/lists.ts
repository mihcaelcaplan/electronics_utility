// The two lists: "main" (at most five, worth a look now) and "notes" (closed, counted by type).
// The server decides which finding is where and why; an analysis without that falls back to ``folded``.
import type { Analysis, Finding } from "./types";

/** Not waived or skipped. */
export const undecided = (f: Finding) => f.decision !== "waived" && f.decision !== "skipped";

/** Stands for itself: not a member of another finding's group. */
const isRow = (f: Finding) => !f.merged_into;

export const inMain = (f: Finding) => (f.list ? f.list === "main" : !f.folded);

export const mainList = (a: Analysis) => a.findings.filter((f) => isRow(f) && inMain(f) && undecided(f));
export const notesList = (a: Analysis) => a.findings.filter((f) => isRow(f) && !inMain(f) && undecided(f));

/** One check covers both decoupling and board edge; they are counted apart. */
export function typeOf(f: Finding): string {
  if (f.check === "return_via" && (f.extra as { need?: string } | undefined)?.need === "cap") return "cap"; // these ask for a capacitor, not for a via
  return f.check !== "edge_decap" ? f.check : f.key.startsWith("decap:") ? "decap" : "edge";
}

export interface NoteType { type: string; title: string; findings: Finding[] }

export function noteTypes(a: Analysis): NoteType[] {
  const titles = new Map(a.lists?.notes.by_type.map((t) => [t.type, t.title]));
  const own: Record<string, string> = { cap: "Needs a capacitor", decap: "Decoupling", edge: "Runs near an edge" };
  const by = new Map<string, NoteType>();
  for (const f of notesList(a)) {
    const type = typeOf(f);
    if (!by.has(type)) by.set(type, { type, title: titles.get(type) ?? own[type] ?? f.check_title, findings: [] });
    by.get(type)!.findings.push(f);
  }
  return [...by.values()].sort((x, y) => y.findings.length - x.findings.length);
}

/** The finding that stands for this one in the lists. */
export function rowOf(a: Analysis, id: string | null): Finding | null {
  const f = a.findings.find((x) => x.id === id);
  return (f?.merged_into && a.findings.find((x) => x.id === f.merged_into)) || f || null;
}

/** Every finding of the group, the one that stands for it first. */
export function membersOf(a: Analysis, f: Finding): Finding[] {
  const ids = f.group?.members?.map((m) => m.id) ?? [f.id];
  const all = ids.map((id) => a.findings.find((x) => x.id === id)).filter((x): x is Finding => !!x);
  return all.length ? all : [f];
}

export const memberName = (row: Finding, m: Finding) => row.group?.members?.find((x) => x.id === m.id)?.name || m.nets[0]?.replace(/^\//, "") || m.refs[0] || m.title;

/** What the board shows for a group: the copper, marks and extent of all its members. */
export function together(fs: Finding[]): Finding {
  if (fs.length === 1) return fs[0];
  const boxes = fs.map((f) => f.bbox).filter((b): b is [number, number, number, number] => !!b);
  const uniq = (xs: string[]) => [...new Set(xs)];
  return {
    ...fs[0],
    nets: uniq(fs.flatMap((f) => f.nets)),
    item_uuids: uniq(fs.flatMap((f) => f.item_uuids)),
    shapes: fs.flatMap((f) => f.shapes),
    bbox: boxes.length
      ? [Math.min(...boxes.map((b) => b[0])), Math.min(...boxes.map((b) => b[1])), Math.max(...boxes.map((b) => b[2])), Math.max(...boxes.map((b) => b[3]))]
      : null,
  };
}
