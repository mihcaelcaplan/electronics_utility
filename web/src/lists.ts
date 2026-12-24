// The two lists: "main" (at most five, worth a look now) and "notes" (closed, counted by type).
// The server decides which finding is where and why; an analysis without that falls back to ``folded``.
import type { Analysis, Finding } from "./types";

/** Not waived or skipped. */
export const undecided = (f: Finding) => f.decision !== "waived" && f.decision !== "skipped";

/** The parts of one connector's entry, the most important first. None if this finding is in no entry, or if waiving left fewer than two. */
export function partsOf(a: Analysis, f: Finding): Finding[] {
  const ids = f.entry?.parts;
  if (!ids?.length) return [];
  const live = a.findings.filter((x) => ids.includes(x.id) && x.decision !== "waived");
  return live.length > 1 ? live : [];
}

/** The part that stands for the entry in the lists: the first that you did not set aside. */
const headOf = (parts: Finding[]) => parts.find(undecided) ?? parts[0];

/** Stands for itself: not a member of another finding's group, nor a later part of a connector's entry. */
const isRow = (a: Analysis) => (f: Finding) => {
  if (f.merged_into) return false;
  const parts = partsOf(a, f);
  return !parts.length || headOf(parts) === f;
};

export const inMain = (f: Finding) => (f.list ? f.list === "main" : !f.folded);

export const mainList = (a: Analysis) => a.findings.filter((f) => undecided(f) && inMain(f) && isRow(a)(f));
export const notesList = (a: Analysis) => a.findings.filter((f) => undecided(f) && !inMain(f) && isRow(a)(f));

/** One check covers both decoupling and board edge; they are counted apart. */
export function typeOf(a: Analysis, f: Finding): string {
  if (partsOf(a, f).length) return "at_connector";
  if (f.check === "return_via" && (f.extra as { need?: string } | undefined)?.need === "cap") return "cap"; // these ask for a capacitor, not for a via
  return f.check !== "edge_decap" ? f.check : f.key.startsWith("decap:") ? "decap" : "edge";
}

/** What Claude says to a finding of the rule checks. part: the same fault as one of its own findings. It decides nothing. */
export interface Verdict { verdict: "part" | "look" | "skip"; finding: string; reason: string }
/** ``raised``: rows it would skip that you moved back up. ``stale``: said about an older file. */
export interface Said { verdicts: Record<string, Verdict>; raised: string[]; stale: boolean }

/** Its word on a row: on all that the row stands for. "skip" only if that is said of every one of them. */
export function wordOn(a: Analysis, row: Finding, said: Said | null): Verdict | null {
  if (!said) return null;
  const all = membersOf(a, row).filter((m) => m === row || !m.merged_into).map((m) => said.verdicts[m.id]);
  return all.find((v) => v?.verdict === "part") ?? all.find((v) => v?.verdict === "look") ?? (all.every(Boolean) ? all[0] : null) ?? null;
}

/** The rows as the page has them, each in one place. up: the main list. look: ranked low, but Claude would look. low: Claude would skip, and
 *  you neither moved it back up nor chose its fix. What was said about an older file moves nothing. */
export function sorted(a: Analysis, said: Said | null): { up: Finding[]; look: Finding[]; low: Finding[]; notes: Finding[] } {
  const word = (f: Finding) => (said?.stale ? null : wordOn(a, f, said)?.verdict);
  const main = mainList(a), notes = notesList(a);
  const isLow = (f: Finding) => word(f) === "skip" && !said!.raised.includes(f.id) && !membersOf(a, f).some((m) => m.decision === "accepted");
  const isLook = (f: Finding) => word(f) === "look";
  return { up: main.filter((f) => !isLow(f)), low: main.filter(isLow), look: notes.filter(isLook), notes: notes.filter((f) => !isLook(f)) };
}

export interface NoteType { type: string; title: string; findings: Finding[] }

export function noteTypes(a: Analysis, rows = notesList(a)): NoteType[] {
  const titles = new Map(a.lists?.notes.by_type.map((t) => [t.type, t.title]));
  const own: Record<string, string> = { at_connector: "Several things at one connector", cap: "Needs a capacitor", decap: "Decoupling", edge: "Runs near an edge" };
  const by = new Map<string, NoteType>();
  for (const f of rows) {
    const type = typeOf(a, f);
    if (!by.has(type)) by.set(type, { type, title: titles.get(type) ?? own[type] ?? f.check_title, findings: [] });
    by.get(type)!.findings.push(f);
  }
  return [...by.values()].sort((x, y) => y.findings.length - x.findings.length);
}

/** The finding that stands for this one in the lists. */
export function rowOf(a: Analysis, id: string | null): Finding | null {
  const f = a.findings.find((x) => x.id === id);
  const lead = (f?.merged_into && a.findings.find((x) => x.id === f.merged_into)) || f || null;
  const parts = lead ? partsOf(a, lead) : [];
  return parts.length ? headOf(parts) : lead;
}

/** The same row in another analysis: another of its findings may stand for it there. */
export const rowKey = (a: Analysis, f: Finding) => (partsOf(a, f).length ? f.entry!.id : f.group?.id) ?? f.id;

export const titleOf = (a: Analysis, f: Finding) => (partsOf(a, f).length && f.entry!.title) || f.title;

/** Everything a row stands for: its group, or all parts of a connector's entry with theirs. */
export function membersOf(a: Analysis, f: Finding): Finding[] {
  const parts = partsOf(a, f);
  return parts.length ? parts.flatMap((p) => faultOf(a, p)) : faultOf(a, f);
}

/** What the board draws of a row: the parts of a connector's entry that you unticked are left out. */
export const drawnOf = (a: Analysis, f: Finding) => (partsOf(a, f).length ? membersOf(a, f).filter(undecided) : membersOf(a, f));

/** Every finding of the group, the one that stands for it first. */
export function faultOf(a: Analysis, f: Finding): Finding[] {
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
