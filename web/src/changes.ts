// The strip above the findings: what changed since your last save, or since a version you choose. It only
// tells: no sound, no notice, no focus change. The page title says it too, until you have seen the strip.
import { api } from "./api";
import { inUse, setHtml, takesText } from "./live";
import type { Analysis, ChangeRow, Changes as Diff, Versions } from "./types";

interface Host {
  analysis: () => Analysis | null;
  esc: (s: string) => string;
  show: (id: string | null, bbox: number[] | null) => void; // open this finding, or only go to the spot
  selected: () => string | null;
  adopt: (a: Analysis) => Promise<void>;
}

const GROUPS = [["worse", "Worse"], ["new", "New"], ["better", "Better"], ["gone", "Gone"], ["no_longer_checked", "No longer checked"]] as const;
const MAX_ROWS = 6;
const PER_CHECK = 3; // while others wait: twelve worse switch nodes must not hide the one new finding
const SEEN_MS = 3000;
const ROOM_FOR_FINDINGS = 130; // px: their heading and the first one

const plural = (n: number, one: string, many = one + "s") => `${n} ${n === 1 ? one : many}`;

/** "14:32" today, else with the date. */
function when(at?: number | null): string {
  if (!at) return "";
  const d = new Date(at * 1000), now = new Date();
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === now.toDateString()) return time;
  return `${d.toLocaleDateString([], { day: "numeric", month: "short", ...(d.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }) })} ${time}`;
}

function since(d: Diff): string {
  const at = when(d.baseline_at);
  const b = d.baseline ?? "";
  if (d.kind === "opened") return `Since the board was opened (saved ${at})`;
  if (d.kind === "pinned") return `Since the version you kept (saved ${at})`;
  if (d.kind === "last") return d.skipped_at ? `Since your save of ${at}` : `Since your last save (${at})`;
  if (b === "KiCad backup") return `Since the KiCad backup of ${at}`;
  return b.startsWith("commit ") ? `Since ${b} (${at})` : `Compared with ${b} (saved ${at})`;
}

export class Changes {
  private key = ""; // the save shown: session, board and count of saves
  private seen = sessionStorage.getItem("emc.changesSeen") ?? "";
  private visibleSince = 0;
  private folded = false;
  private all = false;
  private menu = false;
  private versions: Versions | null = null;
  private failed = "";
  private file = "";

  constructor(private host: Host, private el: HTMLElement) {
    setInterval(() => this.watch(), 500);
    window.addEventListener("resize", () => this.fit());
    el.addEventListener("click", () => this.markSeen());
    el.addEventListener("keydown", (e) => {
      if (e.key !== "Escape" || !this.menu) return;
      e.stopPropagation();
      this.toggleMenu(false);
    });
  }

  private get diff(): Diff | null {
    return this.host.analysis()?.changes ?? null;
  }

  private rows(d: Diff): { r: ChangeRow; g: (typeof GROUPS)[number] }[] {
    const out = [];
    for (const g of GROUPS) {
      const by = new Map<string, ChangeRow[]>(); // by check, in the order of each check's first row
      for (const r of d[g[0]] ?? []) by.set(r.check, [...(by.get(r.check) ?? []), r]);
      for (const rs of by.values()) out.push(...rs.map((r) => ({ r, g })));
    }
    return out;
  }

  /** The first few rows, at most three of a check in a group until every other one had its turn. */
  private few(rows: ReturnType<Changes["rows"]>) {
    if (rows.length <= MAX_ROWS) return rows;
    const n = new Map<string, number>(), first = new Set<number>();
    const pick = (ok: (i: number) => boolean) => rows.forEach((_, i) => first.size < MAX_ROWS && !first.has(i) && ok(i) && first.add(i));
    pick((i) => {
      const k = `${rows[i].g[0]} ${rows[i].r.check}`;
      n.set(k, (n.get(k) ?? 0) + 1);
      return n.get(k)! <= PER_CHECK;
    });
    pick(() => true);
    return rows.filter((_, i) => first.has(i));
  }

  /** You turned to the findings: once seen, the strip makes room for them. */
  movedOn() {
    if (this.seen !== this.key || this.folded || this.menu) return;
    this.folded = true;
    this.render();
  }

  render() {
    const { el, host } = this, a = host.analysis(), d = this.diff;
    this.title();
    if (inUse(el, () => this.render())) return;
    if (!a || !d) return void setHtml(el, "");
    const key = `${a.session}|${a.board.path}|${d.seq}`;
    if (key !== this.key) {
      this.key = key;
      this.visibleSince = 0;
      this.all = this.menu = false;
      this.folded = this.seen === key;
      this.failed = "";
      this.title();
    }
    const { esc } = host;
    const rows = d.compared ? this.rows(d) : [];
    const open = rows.length > 0 && !this.folded;
    const shown = this.all ? rows : this.few(rows);
    const nothing = d.compared && !rows.length && !d.waiting_for_refill?.length;
    const line = !d.compared ? "No earlier save to compare with yet" : since(d);
    const flat = nothing || (rows.length > 0 && this.folded); // one line
    const sum = !d.compared || open ? "" : `<span class="${nothing ? "muted" : ""}">${esc(d.summary ?? "")}</span>`;
    const small = [
      d.unchanged ? `${d.unchanged} unchanged` : "",
      d.ignored ? `${plural(d.ignored, "tiny change")} ignored` : "",
      d.regrouped ? `${d.regrouped} now part of another finding, or no longer` : "",
    ].filter(Boolean).join(" · ");
    const waits = d.waiting_for_refill?.length ?? 0;
    const notes = [
      d.refill ? `<div class="cwarn">⚠ ${esc(d.refill)}${waits ? ` ${plural(waits, "change")} on planes and pours ${waits === 1 ? "waits" : "wait"} for that.` : ""}</div>` : "",
      d.skipped_at ? `<div class="muted">Your last save (${when(d.skipped_at)}) had unfilled zones, so this is compared with the one before it that did not.</div>`
        : d.compared && d.baseline_stale && !d.refill ? `<div class="muted">The zones looked unfilled in that version too: rows about planes may come from the refill alone.</div>` : "",
      d.pending ? `<div class="muted cpend"><span class="spinner"></span>${esc(d.pending)}</div>` : "",
      d.error || this.failed ? `<div class="error-text">${esc(this.failed || d.error)}</div>` : "",
    ].join("");
    const html = `<div class="chead"><span class="cline ${flat ? "flat" : ""}" title="${flat ? esc([line, d.summary, small].filter(Boolean).join(". ")) : ""}"><b>${esc(line)}</b> ${sum}</span><span class="cbtns">${
        rows.length ? `<button class="linkbtn" data-fold aria-expanded="${open}">${open ? "hide" : "show"}</button>` : ""
      }<button class="linkbtn" data-menu aria-expanded="${this.menu}">compare with ▾</button></span></div>
      ${this.menu ? this.menuHtml(d) : ""}${notes}${
        open ? `<ul class="crows">${shown.map(({ r, g }, i) => this.row(r, g, i ? shown[i - 1].g[0] : "")).join("")}</ul>` : ""
      }${open && (small || rows.length > shown.length) ? `<div class="cfoot muted">${rows.length > shown.length ? `<button class="linkbtn" data-all>${rows.length - shown.length} more</button> · ` : ""}${small}</div>` : ""}`;
    const tall = el.offsetHeight, panel = el.closest(".panel")!, at = document.activeElement;
    if (setHtml(el, html)) this.bind(rows);
    this.fit();
    // you are typing further down (a waiver's reason): what you type into stays where it is
    if (at && takesText(at) && panel.contains(at) && el.compareDocumentPosition(at) & Node.DOCUMENT_POSITION_FOLLOWING) panel.scrollTop += el.offsetHeight - tall;
    requestAnimationFrame(() => this.fit()); // the batch bar may have come or gone since
  }

  /** The rows scroll in what is left of the panel once the first finding below has its place. */
  private fit() {
    const list = this.el.querySelector<HTMLElement>(".crows"), panel = this.el.closest<HTMLElement>(".panel")!;
    if (!list) return;
    const bar = document.getElementById("batchBar")!;
    const others = this.el.offsetTop - panel.offsetTop + this.el.offsetHeight - list.offsetHeight + (bar.hidden ? 0 : bar.offsetHeight);
    const room = panel.clientHeight - others - ROOM_FOR_FINDINGS;
    const max = `${Math.round(Math.min(Math.max(room, 96), panel.clientHeight * 0.4))}px`;
    if (list.style.maxHeight !== max) list.style.maxHeight = max;
  }

  private row(r: ChangeRow, g: (typeof GROUPS)[number], before: string): string {
    const { esc } = this.host;
    const num = (v: number) => +v.toPrecision(3);
    const worst = r.judged_by === "extent" && r.after != null ? ` · worst ${num(r.after)} ${r.unit}` : "";
    const limit = r.limit != null ? ` <span class="muted">limit ${num(r.limit)} ${esc(r.unit)}</span>` : "";
    const edge = r.top && (g[0] === "worse" || g[0] === "new") ? ` ${g[0]}` : "";
    const on = !!r.id && r.id === this.host.selected();
    return `<li><button class="crow${edge}" data-row="${esc(r.id ?? r.before_id ?? "")}" aria-pressed="${on}" title="${on ? "Go to its text below" : r.id ? "Show it on the board" : "Show where it was"}">
      <span class="cgroup">${g[0] === before ? "" : g[1]}</span>
      <span class="cwhat">${esc(r.title)}<span class="cval">${esc(r.change)}${esc(worst)}${limit}</span>${r.note ? `<span class="muted">${esc(r.note)}</span>` : ""}</span></button></li>`;
  }

  private menuHtml(d: Diff): string {
    const { esc } = this.host, v = this.versions;
    const item = (kind: string, text: string, side = "", value = "", on = false) =>
      `<button data-cmp="${kind}" data-value="${esc(value)}" aria-pressed="${on}"><span>${esc(text)}</span><span class="muted">${esc(side)}</span></button>`;
    if (!v) return `<div class="cmenu muted">Looking for versions…</div>`;
    const list = (title: string, items: string[], none: string) => `<h5>${title}</h5>${items.length ? `<div class="cscroll">${items.join("")}</div>` : `<div class="muted cnone">${none}</div>`}`;
    return `<div class="cmenu">
      ${item("last", "Last save", when(v.last) || "none yet", "", d.choice === "last")}
      ${item("opened", "As it was when opened", when(v.opened), "", d.choice === "opened")}
      ${v.pinned ? item("pinned", "The version you kept", when(v.pinned), "", d.choice === "pinned") : ""}
      ${item("pin", "Keep the version shown now, and compare with it from here on")}
      ${list("KiCad backups", v.backups.map((b) => item("backup", when(b.at), b.same ? "same as now" : "", b.name)), "none beside this board")}
      ${list("Git commits", v.commits.map((c) => item("commit", c.subject, when(c.at), c.id)), "none for this board")}
      <h5>Another file</h5>
      <form class="cfile"><input type="text" id="cmpFile" spellcheck="false" placeholder="path to a .kicad_pcb" aria-label="Path to another board file" value="${esc(this.file)}" /><button class="btn" data-file>Compare</button></form>
      <div class="muted cnone">Versions other than your saves are analysed first, which takes as long as opening the board. They are only read.</div>
    </div>`;
  }

  private bind(rows: ReturnType<Changes["rows"]>) {
    const { el } = this;
    const on = (sel: string, fn: (b: HTMLElement) => void) => el.querySelectorAll<HTMLElement>(sel).forEach((b) => b.addEventListener("click", () => fn(b)));
    on("[data-fold]", () => ((this.folded = !this.folded), this.render()));
    on("[data-all]", () => ((this.all = true), this.render()));
    on("[data-menu]", () => this.toggleMenu(!this.menu));
    on("[data-cmp]", (b) => this.choose(b.dataset.cmp!, b.dataset.value));
    on("[data-row]", (b) => {
      const r = rows.find(({ r }) => (r.id ?? r.before_id) === b.dataset.row)?.r;
      if (r) this.host.show(r.id, r.bbox);
    });
    const input = el.querySelector<HTMLInputElement>("#cmpFile");
    input?.addEventListener("input", () => (this.file = input.value));
    el.querySelector("form")?.addEventListener("submit", (e) => {
      e.preventDefault();
      input!.blur(); // done typing: the strip may be drawn again
      if (this.file.trim()) void this.choose("file", this.file.trim());
    });
  }

  private async toggleMenu(on: boolean) {
    this.menu = on;
    this.versions = null;
    this.render();
    if (!on) return;
    try {
      this.versions = await api.versions();
    } catch (e) {
      this.menu = false;
      this.failed = `Could not list the versions: ${(e as Error).message}`;
    }
    this.render();
  }

  private async choose(kind: string, value = "") {
    this.menu = this.folded = false;
    this.failed = "";
    try {
      await this.host.adopt(await api.compareWith(kind, value));
    } catch (e) {
      this.failed = `Could not compare: ${(e as Error).message}`;
    }
    this.render();
  }

  /** Seen: on screen for three seconds in a row, in a page that has the focus. */
  private watch() {
    if (this.seen === this.key || !this.key) return;
    const box = this.el.getBoundingClientRect(), panel = this.el.closest(".panel")!.getBoundingClientRect();
    const there = document.hasFocus() && box.height > 0 && box.top < panel.bottom - 20 && box.bottom > panel.top + 20;
    if (!there) this.visibleSince = 0;
    else if (!this.visibleSince) this.visibleSince = performance.now();
    else if (performance.now() - this.visibleSince >= SEEN_MS) this.markSeen();
  }

  private markSeen() {
    this.seen = this.key;
    sessionStorage.setItem("emc.changesSeen", this.key);
    this.title();
  }

  private title() {
    const a = this.host.analysis(), h = this.diff?.headline;
    const t = !a ? "EMC routing advisor" : h && this.seen !== `${a.session}|${a.board.path}|${this.diff!.seq}` ? `${h} · ${a.board.name}` : a.board.name;
    if (document.title !== t) document.title = t;
  }
}
