// The line that is always there: what the page last saw in KiCad (left) and what it waits for (right).
// Only words are worked out here; main.ts draws them. No page in here: web/tests runs it as it is.
export type Sync = "unknown" | "ok" | "busy" | "stale" | "unreadable" | "offline" | "other";

export interface Seen {
  sync: Sync;
  why: string;
  at: string; // "12:39", of the save that is shown
  writing: string; // a write in progress, in words
  /** on: this board is open there; empty: no board; other: another board; off: KiCad does not answer; ask: not known yet */
  kicad: "on" | "empty" | "other" | "off" | "ask";
  other: string; // the board KiCad shows instead
  follow: boolean; // read again by itself after a save
}

/** Two boards by name; where the names are the same, with the folder in which their paths differ. */
export function apart(there: string, here: string): [string, string] {
  const a = there.split("/").filter(Boolean), b = here.split("/").filter(Boolean), x = a.pop() ?? "", y = b.pop() ?? "";
  if (x !== y || !a.length || !b.length) return [x, y];
  while (a.length > 1 && b.length > 1 && a[a.length - 1] === b[b.length - 1]) a.pop(), b.pop();
  return [`${x} in folder ${a[a.length - 1]}`, `${y} in folder ${b[b.length - 1]}`];
}

/** good: seen just now; need: waits for you; bad: failed or lost; idle: known, and nothing to do; busy: working */
export type Dot = "good" | "need" | "bad" | "idle" | "busy";
export interface SeenLine { dot: Dot; head: string; rest: string; act: "" | "reanalyse" | "kicad"; label: string }

export function seenLine(s: Seen): SeenLine {
  const line = (dot: Dot, head: string, rest = "", act: SeenLine["act"] = "", label = ""): SeenLine => ({ dot, head, rest, act, label });
  if (s.sync === "offline") return line("bad", "Connection lost", "The advisor does not answer. What you see may be old. This page tries again by itself");
  if (s.sync === "other") return line("need", "Another board is open in the advisor");
  if (s.writing) return line("busy", s.writing);
  if (s.sync === "unknown") return line("busy", "Looking at the board file");
  if (s.sync === "busy") return line("busy", "New save seen", "working it out");
  if (s.sync === "stale") return line("need", "The board changed", `${s.why ? `${s.why}. ` : ""}You see the save of ${s.at}`, "reanalyse", "Read it now");
  if (s.sync === "unreadable") return line("bad", "The board file cannot be read", `You see the save of ${s.at}`, "reanalyse", "Try again");
  const save = `save of ${s.at} read`;
  const go = s.kicad === "on" ? "Go to KiCad" : s.kicad === "other" ? "Switch KiCad" : s.kicad === "ask" ? "" : "Open in KiCad";
  if (s.kicad === "other") return line("need", "KiCad shows another board", `${s.other ? `${s.other}. ` : ""}Here: ${save}`, "kicad", go);
  if (!s.follow) return line("idle", "Not reading new saves by itself", save, go ? "kicad" : "", go);
  if (s.kicad === "on") return line("good", "Following KiCad", save, "kicad", go);
  const rest = s.kicad === "ask" ? "" : s.kicad === "empty" ? "KiCad has no board open" : "KiCad is not connected";
  return line("idle", "Following the board file", [save, rest].filter(Boolean).join(". "), go ? "kicad" : "", go);
}

export interface Waits {
  job: string; // a job of yours that is running, with its step
  settling: boolean; // the schematic was just closed
  closing: boolean; // you went to close it
  paste: { sheet: string; refs: string[]; copied: boolean }[];
  other: string; // the server's own line, where nothing can be pasted
  wrong: { refs: string[]; sheet: string; moving: boolean } | null; // on the wrong sheet; ``sheet``: the right one
  notes: number; // further notes to settle
  dropped: number; // queued moves that a save made impossible
  reroute: string; // what you are rerouting in KiCad
  seen: string; // the last thing that was seen
}
/** ``title``: for the browser tab, "" if nothing waits for you. ``bold``: the sheet, at the end of ``text``. */
export interface WaitLine { kind: "" | "need" | "busy"; text: string; bold: string; act: "" | "show" | "copy"; title: string }

export const listed = (x: string[]) => (x.length > 3 ? `${x.slice(0, 2).join(", ")} and ${x.length - 2} more` : x.join(", "));

export function waitLine(w: Waits): WaitLine {
  const need = (text: string, title: string, act: WaitLine["act"] = "show", bold = ""): WaitLine => ({ kind: "need", text, bold, act, title });
  if (w.job) return { kind: "busy", text: w.job, bold: "", act: "", title: "" };
  if (w.settling) return { kind: "busy", text: "The schematic was closed. The advisor writes it in a moment", bold: "", act: "", title: "" };
  if (w.wrong) return w.wrong.moving
    ? need(`${listed(w.wrong.refs)} ${w.wrong.refs.length > 1 ? "move" : "moves"} once the schematic is closed, to`, "Waiting", "show", w.wrong.sheet)
    : need(`${listed(w.wrong.refs)} ${w.wrong.refs.length > 1 ? "are" : "is"} on the wrong sheet`, "Wrong sheet");
  if (w.closing && (w.paste.length || w.other || w.notes)) return need("Waiting for you to save and close the schematic", "Waiting");
  const copied = w.paste.find((p) => p.copied), p = w.paste[0];
  if (copied) return need(`Waiting for ${listed(copied.refs)}, saved on`, "Waiting", "copy", copied.sheet);
  if (p) return w.paste.length > 1
    ? need(`${listed(w.paste.flatMap((x) => x.refs))} are not in the schematic yet, on ${w.paste.length} sheets`, "Waiting")
    : need(`${listed(p.refs)} ${p.refs.length > 1 ? "are" : "is"} not in the schematic yet:`, "Waiting", "show", p.sheet);
  if (w.other) return need(w.other, "Waiting");
  if (w.notes) return need(`${w.notes === 1 ? "One thing needs" : `${w.notes} things need`} you in Changes`, "Needs you");
  if (w.dropped) return need(`${w.dropped === 1 ? "One queued move was" : `${w.dropped} queued moves were`} dropped by your save`, "Needs you");
  if (w.reroute) return need(`Waiting for your save of the reroute: ${w.reroute}`, "Waiting", "");
  return { kind: "", text: w.seen ? `Last seen: ${w.seen}` : "Not waiting for anything", bold: "", act: "", title: "" };
}
