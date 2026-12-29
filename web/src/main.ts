import { CapsBlock } from "./caps";
import { Cowork } from "./cowork";
import "./style.css";
import { api, conn, kicadRefill, known, moveApi, partsApi, type DroppedMove, type Handoff, type PartsChoice } from "./api";
import { inUse, setHtml, shortcutsOff } from "./live";
import { Changes } from "./changes";
import { densityHtml, scoreAt, scoreHtml } from "./density";
import { fabLine, Gerbers, openFab, Ordering, ruleNotes, ruleTags } from "./fab";
import { apart, seenLine, waitLine, type Sync } from "./kline";
import { netTint, OTHER } from "./nettint";
import { BoardView, layerColor } from "./render";
import { drawnOf, faultOf, inMain, mainList, memberName, membersOf, noteTypes, partsOf, rowKey, rowOf, sorted, titleOf, together, typeOf, undecided, wordOn } from "./lists";
import { LoopScreen } from "./loops";
import { Moves, planeHtml } from "./moves";
import { counts as tabCounts, Nav, neighbour, tabForKey, TABS, type Tab } from "./nav";
import { Pieces } from "./pieces";
import { QuestionBlock } from "./questions";
import { GradedTab } from "./graded";
import { canDraw, drawn as sketchOf, ReviewTab, sides, sketchNote, type Side } from "./review";
import { Shapes } from "./reshape";
import { ROLE_LABEL, SetupFlow, type Step } from "./setup";
import { moveOf } from "./step";
import type { Analysis, BoardGeom, CheckProgress, Finding, Pointer, SetupPatch, Shape, Status, Step as NextStep } from "./types";

const $ = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;

const nav = new Nav();
const view = new BoardView($<HTMLCanvasElement>("board"));
(window as unknown as { emcView: BoardView }).emcView = view; // for poking at the view from the console
const moves = new Moves(
  {
    view,
    toast: (m, k) => toast(m, k),
    esc: (x) => esc(x),
    canReload: () => !!lastStatus.kicad_can_reload,
    kicadHasItOpen: () => !!lastStatus.kicad_has_it_open,
    boardName: () => (analysis ? `${analysis.board.name}.kicad_pcb` : "the board"),
    layers: () => (view.active && view.visible.has(view.active) ? [view.active] : [...view.visible]),
    onChange: () => {
      renderBatchBar();
      renderTabs();
      renderKline();
      renderBatch();
      renderFindings();
      renderDropped();
    },
    openBatch: () => goTab("changes"),
    cannotCheck: () => tooOld(),
    fabName: () => analysis?.fab.fab ?? "",
    reroute: (uuid: string, ripUp: boolean) => rerouteInKiCad({ uuids: [uuid], ripUp, byKey: true }),
  },
  document.getElementById("movesPanel")!,
);
const pieces = new Pieces(
  {
    view,
    analysis: () => analysis,
    esc: (x) => esc(x),
    toast: (m, k) => toast(m, k),
    onChange: () => {
      renderLayerBar();
      renderSetup();
    },
  },
  document.getElementById("piecesBox")!,
  document.getElementById("pieceTip")!,
);
const changes = new Changes(
  {
    analysis: () => analysis,
    esc: (x) => esc(x),
    show: (id, bbox) => {
      if (id && analysis?.findings.some((f) => f.id === id)) {
        return select(id, true);
      }
      view.setFinding(null);
      if (bbox) view.zoomTo(bbox);
    },
    selected: () => selected,
    adopt: async (a) => {
      await adopt(a);
      renderAll();
    },
    waiting: () => waitingTitle,
  },
  document.getElementById("changes")!,
);
const ordering = new Ordering(
  {
    analysis: () => analysis,
    pick: () => pickFab(),
    setup: () => goTab("setup"),
    retry: () => void retryCheck(),
    show: ([x, y], label) => {
      const spot = { type: "circle", layer: null, coords: [x, y], style: "problem", width: 0.6, text: label };
      view.setFinding({ nets: [], shapes: [spot], bbox: [x - 2.5, y - 2.5, x + 2.5, y + 2.5] } as unknown as Finding, true);
      toast(label);
    },
  },
  document.getElementById("ordering")!,
);
const gerbers = new Gerbers({ analysis: () => analysis, toast: (m, k) => toast(m, k), soon: () => pollSoon() }, document.getElementById("gerbers")!);
let canRaise = false; // can this server bring a KiCad window to the front?
void known("/api/fab/export").then((yes) => ((gerbers.there = yes), gerbers.render()));
void known("/api/kicad/front").then((yes) => ((canRaise = yes), yes && renderCaps()));

const loopScreen: LoopScreen = new LoopScreen(
  {
    view,
    analysis: () => analysis,
    esc: (x) => esc(x),
    toast: (m, k) => toast(m, k),
    leave: (to) => {
      if (to?.stackup) openSetup("stackup");
      else if (to?.finding) select(to.finding, true);
      else goBack();
    },
    onChange: () => (renderTabs(), selected && !loopScreen.active ? renderFindings() : undefined),
    answered: () => pollSoon(),
    reranking: () => lastStatus.reranking ?? "",
    capacitor: (need, said) => stitch.capacitor(need, said),
    name: (n) => analysis?.roles[n]?.display ?? n,
  },
  $("loopView"),
);

const review = new ReviewTab(
  {
    show: (f, zoom) => nav.tab === "review" && view.setFinding(f, zoom),
    static: (id) => analysis?.findings.find((f) => f.id === id),
    openStatic: (id) => (analysis?.findings.some((f) => f.id === id) ? samePlace(() => select(id)) : toast("That finding is gone: the board was saved since.")),
    openRules: () => (goTab("problems"), select(null)),
    decideStatic: async (ids, action, reason) => {
      const all = [...new Set(ids.flatMap((id) => { const f = analysis?.findings.find((x) => x.id === id); return f ? faultOf(analysis!, f).map((m) => m.id) : []; }))];
      if (all.length) await decideOn(all[0], action, reason, all);
    },
    toast: (m, k) => toast(m, k),
    onChange: () => {
      renderTabs();
      const s = review.state, now = JSON.stringify([s?.review?.at, s?.stale, s?.raised, s?.review?.verdicts, s?.review?.findings.map((f) => !!f.drawn)]);
      if (now !== saidWas) (saidWas = now), renderFindings();
    },
  },
  $("v-review"),
);
let saidWas = ""; // what Claude had said when the list was drawn last
let sketch: Side | null = null; // Claude's drawing on the page of a rule finding, instead of the rule's own marks
let lowOpen = false; // the rows that Claude would skip are unfolded

/** The rows as the list has them. */
const rows = (a: Analysis) => sorted(a, review.said);
/** The main list, with what Claude would skip at its end. */
const ranked = (a: Analysis) => { const r = rows(a); return [...r.up, ...r.low]; };

/** The finding of the review that a rule finding is part of. */
function ofReview(row: Finding | null | undefined) {
  const v = row && analysis ? wordOn(analysis, row, review.said) : null;
  return v?.verdict === "part" ? review.finding(v.finding) : undefined;
}

/** From one list to the other: the board stays as it is, unless the place is not on the screen. */
function samePlace(go: () => void) {
  const was = view.camera();
  go();
  view.look(was);
  const b = view.shown?.bbox;
  if (b && !view.sees(b)) view.zoomTo(b);
}

/** What Claude says to a row, in a word. */
function wordTag(row: Finding): string {
  const v = wordOn(analysis!, row, review.said), old = review.said?.stale;
  if (!v) return "";
  const n = (review.state?.review?.findings.findIndex((f) => f.id === v.finding) ?? -1) + 1;
  const text = v.verdict === "part" ? `Review ${n || "?"}` : v.verdict === "look" ? "Claude would look" : "Claude would skip";
  return `<span class="tag ai${old ? " off" : ""}" title="${esc((old ? "Said before you saved the board. " : "") + (v.reason || (v.verdict === "part" ? "The same fault as this finding of the review" : "")))}">${text}${old ? "?" : ""}</span>`;
}

/** What Claude says to the open problem, with the way to the review and its drawings. */
function wordBlock(row: Finding): string {
  const s = review.said, v = wordOn(analysis!, row, s);
  if (!s) return "";
  const old = s.stale ? ` <span class="tag off">before you saved the board</span>` : "";
  if (!v) return `<div class="aiword muted small">${s.stale ? "Claude has not seen this one: the board was saved after the review." : "Claude did not judge this one."}</div>`;
  if (v.verdict === "part") {
    const f = ofReview(row), n = review.state!.review!.findings.indexOf(f!) + 1;
    if (!f) return "";
    const pics = f.drawn ? `<div class="seg-group"><button class="seg ${sketch ? "" : "on"}" data-sketch="" aria-pressed="${!sketch}">The rule's marks</button>${sides(f, sketch, "data-sketch")}</div>${sketchNote(f, sketch)}` : "";
    return `<div class="aiword"><div><b>Part of finding ${n} of the review:</b> <button class="linkbtn" data-airev="${esc(f.id)}">${esc(f.title)}</button>${old}</div>${pics}</div>`;
  }
  const up = s.raised.includes(row.id), main = inMain(row) && !s.stale;
  return `<div class="aiword"><div><b>Claude would ${v.verdict === "look" ? "look at this" : "skip this"}:</b> ${esc(v.reason)}${old}</div>${v.verdict === "skip" && main ? `<div class="small">${up ? `You moved it back up. <button class="linkbtn" data-raise="">Move it down again</button>` : `<button class="linkbtn" data-raise="1">Move it back up</button>`}</div>` : ""}</div>`;
}
const graded = new GradedTab(
  {
    show: (f, zoom) => nav.tab === "tests" && view.setFinding(f, zoom),
    board: () => ({
      path: conn.board,
      refs: (refs) => {
        const at = view.partBounds(refs);
        return at.length ? ({ nets: [], shapes: at.map(([x0, y0, x1, y1]) => ({ type: "line", layer: null, coords: [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]], style: "problem", width: 0.2, text: "" })), bbox: [Math.min(...at.map((b) => b[0])), Math.min(...at.map((b) => b[1])), Math.max(...at.map((b) => b[2])), Math.max(...at.map((b) => b[3]))] } as unknown as Finding) : null;
      },
    }),
    open: (path) => void openPath(path, "tests"),
    toast: (m, k) => toast(m, k),
    onChange: () => renderTabs(),
  },
  $("v-tests"),
);
const shapes = new Shapes(
  {
    view,
    analysis: () => analysis,
    esc: (x) => esc(x),
    write: (what, run) => write(what, run),
    writing: () => !!writing(),
    blocked: () => tooOld() || (lastStatus.kicad_has_it_open && !lastStatus.kicad_can_reload ? "KiCad has this board open in a window the advisor cannot reach, so it could not reload it after writing. Close it there, or switch KiCad to this board with the button at the top." : ""),
    reread: async () => adopt(await api.reanalyse()),
    rollBack: (id) => rollBack(id),
    onChange: () => renderTabs(),
  },
  $("v-shapes"),
);
const shownTabs = () => TABS.filter(([t]) => (t !== "tests" || graded.there) && (t !== "shapes" || shapes.there));

// ---- the tabs ------------------------------------------------------------------------------

interface Go { from?: string | null; loop?: string; move?: { ref: string; dx: number; dy: number; turn: number }; step?: Step; net?: string }
const tops: Partial<Record<Tab, number>> = {}; // how far each tab was scrolled
let camera: ReturnType<BoardView["camera"]> | null = null; // the board as you left it on Problems

/** Another kind of work beside the same picture. ``from``: the problem whose link you followed, for "Back to the problem". */
function goTab(t: Tab, o: Go = {}) {
  if (!analysis) return;
  const was = nav.tab;
  tops[was] = $(`v-${was}`).scrollTop;
  nav.go(t, o.from ?? null);
  if (was !== t) {
    if (was === "problems") camera = view.camera();
    if (moves.tool !== "view") moves.setTool("view");
    if (was === "loops") loopScreen.close();
    if (was === "shapes") shapes.close();
    if (was === "setup" && setupFlow.active) setupFlow.close(); // answers not saved yet are kept
    for (const [x] of TABS) $(`v-${x}`).hidden = x !== t;
    if (t === "tests") void graded.refresh(); // a review may have ended since
    if (t === "loops" && pieces.on) pieces.toggle();
    view.setFinding(onBoard());
    updateGhosts();
    if (t === "problems" && camera) view.look(camera);
    if (t === "changes") showWritten();
    renderAll();
    $(`v-${t}`).scrollTop = tops[t] ?? 0;
  }
  if (t === "shapes" && was !== t) shapes.open();
  if (t === "loops" && (was !== t || o.loop)) loopScreen.open(o.loop, o.move);
  if (t === "setup" && o.step) setupStep(o.step, o.net);
  renderTabs();
  if (document.activeElement?.getAttribute("role") === "tab") $(`t-${t}`).focus(); // the keyboard stays on the open tab
}

/** Back to the problem you came from, or to the list. */
function goBack() {
  const id = nav.from;
  goTab("problems");
  if (id && id !== selected && analysis?.findings.some((f) => f.id === id)) select(id);
}

/** The problem whose page is open; null in another tab or in the list. */
const here = () => (nav.tab === "problems" ? selected : null);

function showLoops(on: boolean, id?: string, move?: Go["move"]) {
  if (!on) return goTab("problems");
  goTab("loops", { from: here() ?? nav.from, loop: id, move });
}

function renderTabs() {
  const el = $("tabs"), a = analysis, bar = $("backBar");
  el.hidden = !a;
  if (!a) return void (bar.hidden = true);
  const b = a.batch, s = a.fab.order?.summary;
  const n = tabCounts({
    review: review.state ? { found: review.waiting, stale: review.state.stale, failed: !!review.state.error } : undefined,
    main: rows(a).up.length + rows(a).look.length,
    loops: loopScreen.counted,
    waiting: stitch.waiting + (moves.dropped.length + lostMoves.length ? 1 : 0),
    failed: !!batchResult && !batchResult.ok,
    ready: b.items.length + moves.approved.length,
    questions: asking.above().length + guessesBehindMain(a).length,
    fab: { picked: !!a.fab.build, ran: s ? s.ran : null, under: s?.meets === false ? (s.hard_count ?? 0) : 0, atLeast: !!s?.categories.some((c) => c.kind === "hard" && c.at_least), partly: !!s?.ran && s.meets == null },
  });
  setHtml(el, shownTabs().map(([t, name]) => {
    const c = n[t];
    return `<button class="tab" role="tab" id="t-${t}" data-tab="${t}" aria-controls="v-${t}" aria-selected="${nav.tab === t}" tabindex="${nav.tab === t ? 0 : -1}">${name}${c ? `<span class="n ${c.kind}" title="${esc(c.title)}">${c.n}<span class="vh"> ${esc(c.title)}</span></span>` : ""}</button>`;
  }).join(""));
  const from = nav.from ? a.findings.find((f) => f.id === nav.from) : null;
  bar.hidden = !from;
  setHtml(bar, from ? `<button class="btn quiet" data-back title="${esc(from.title)}">‹ Back to the problem<span class="muted"> ${esc(from.title)}</span></button>` : "");
}
$("tabs").addEventListener("click", (e) => {
  const t = (e.target as HTMLElement).closest<HTMLElement>("[data-tab]")?.dataset.tab as Tab | undefined;
  if (!t) return;
  if (t === nav.tab && t === "problems") select(null); // once more on Problems: the list
  else goTab(t);
});
$("tabs").addEventListener("keydown", (e) => {
  const t = tabForKey(e.key, nav.tab, shownTabs());
  if (!t) return;
  e.preventDefault();
  e.stopPropagation();
  goTab(t);
  $(`t-${t}`).focus();
});
$("backBar").addEventListener("click", (e) => (e.target as HTMLElement).closest("[data-back]") && goBack());
document.addEventListener("click", (e) => {
  const b = (e.target as HTMLElement).closest<HTMLElement>("[data-go]");
  if (b) goTab(b.dataset.go as Tab, { from: here() });
});

/** Why KiCad here can check nothing on this board; "" if it can. */
function tooOld(): string {
  return analysis?.warnings?.find((w) => w.code === "kicad_too_old")?.message ?? "";
}

function pickFab() {
  if (!analysis) return;
  openFab($("partsDialog") as HTMLDialogElement, analysis, async (build) => {
    if (build === analysis!.fab.build) return "";
    try {
      await adopt(await api.setup({ fab_build: build }));
      await moves.load();
    } catch (e) {
      return `Could not save: ${(e as Error).message}`;
    }
    toast(build ? `Fixes are being checked again, now against ${analysis!.fab.fab}'s published rules too.` : "Fixes are no longer checked against a fab.");
    renderAll();
    return "";
  });
}

async function retryCheck() {
  try {
    await adopt(await api.retryCheck());
    await moves.load();
    await pollOnce();
  } catch (e) {
    toast(`Could not check again: ${(e as Error).message}`, "error");
  }
  renderAll();
}
document.addEventListener("click", (e) => (e.target as HTMLElement).closest("[data-retry-check]") && void retryCheck());

async function stopCheck() {
  try {
    await api.stopCheck();
  } catch (e) {
    toast(`Could not stop the check: ${(e as Error).message}`, "error");
  }
  pollSoon();
}
document.addEventListener("click", (e) => (e.target as HTMLElement).closest("[data-stop-check]") && void stopCheck());

let analysis: Analysis | null = null;
let selected: string | null = null;
/** The open problem, once the checks no longer find it: its page stays, and says how it ended. */
let gone: { group: Finding[]; at: number; unchecked: boolean } | null = null;
let member: string | null = null; // of the open group: this one alone; null: all of them
let openNoteType: string | null = null; // the type of note whose cards are listed
let autoReanalyse = localStorage.getItem("emc.auto") !== "0";
let reanalysing = false;
let density: { id: string; mm: number; busy?: boolean } | null = null; // where the stitching slider stands, while that is not what is planned
let showBefore = false; // before/after toggle for the selected finding's fix preview
let waiving: string | null = null; // finding id with the waiver reason box open
const waiveDraft = new Map<string, string>(); // reasons typed but not saved, by finding id
let showDismissed = false;
let lastStatus: Status = { open: false, session: "" };

// ---- one board, copper and findings together ------------------------------------------------

/** Show this analysis, with the copper of the same file version: both change at once, or neither.
 *  Replies can cross on the way; an older one never replaces a newer one. */
async function adopt(a: Analysis): Promise<void> {
  let geom: BoardGeom | null = null;
  for (let i = 0; a.board.fingerprint.sha1 !== (geom?.sha1 ?? view.rev); i++) {
    if (i > 4) throw new Error("the board keeps changing while it is being read");
    if (i) a = await api.analysis();
    geom = await api.board();
  }
  if (analysis && a.session === analysis.session && a.version < analysis.version) return;
  const first = !analysis;
  const old = analysis?.findings.find((x) => x.id === selected), was = old ? { group: membersOf(analysis!, old), at: visibleFindings().findIndex((f) => f.id === selected) } : null;
  const key = old && rowKey(analysis!, old);
  analysis = a;
  if (geom && geom.sha1 !== view.rev) {
    view.setBoard(geom, !first);
    moves.forgetHit();
  }
  applyNetColours();
  if (selected) {
    // the same fault may be led by another of its findings now
    const f = rowOf(a, a.findings.find((x) => !x.merged_into && rowKey(a, x) === key)?.id ?? selected);
    selected = f?.id ?? null;
    if (!f && was) gone = { ...was, unchecked: !!a.changes?.no_longer_checked?.some((r) => (r.before_id ?? r.id) === old!.id) };
    if (member && !(f && membersOf(a, f).some((x) => x.id === member))) member = null;
    if (!loopScreen.active) view.setFinding(onBoard()); // the loop screen has the board to itself
  } else if (gone) {
    const f = a.findings.find((x) => !x.merged_into && gone!.group.some((g) => g.id === x.id || (g.check === x.check && g.key === x.key)));
    if (f) (selected = rowOf(a, f.id)!.id), (gone = null); // it is back
    if (nav.tab === "problems") view.setFinding(onBoard());
  }
}

/** The finding you act on: the open one, or the one you picked of its group. */
function current(): Finding | null {
  return analysis?.findings.find((f) => f.id === (member ?? selected)) ?? null;
}

/** What the board highlights: the one you picked, or all that the open finding stands for. */
function onBoard(): Finding | null {
  if (nav.tab === "review") return review.shown;
  if (nav.tab === "tests") return graded.shown;
  if (nav.tab !== "problems") return null;
  if (sketch && canDraw(ofReview(analysis?.findings.find((x) => x.id === selected)), sketch)) return sketchOf(ofReview(analysis!.findings.find((x) => x.id === selected)), sketch);
  if (gone) {
    const caps = stitch.placed(gone.group.map((f) => f.id)), box = together(gone.group).bbox;
    return { nets: [], shapes: caps, bbox: box } as unknown as Finding;
  }
  const f = analysis?.findings.find((x) => x.id === selected);
  const parts = f ? drawnOf(analysis!, f) : [];
  const g = !f ? null : member ? current() : parts.length ? together(parts) : { ...f, nets: [], shapes: [] }; // every part of the entry unticked
  const step = g && g.check === "hot_loop" ? (g.extra?.step as NextStep | undefined) : undefined;
  const there = loopScreen.ghost(step ?? null), to: Shape[] = [];
  if (there.length) to.push({ type: "line", layer: null, coords: [...there, there[0]], style: "fix", width: 0.1, text: "" }, { type: "label", layer: null, coords: there[0], style: "measure", width: 0, text: `${step!.move!.ref} here` });
  const marks = g ? [...stitch.marks(drawnIds()), ...to] : [];
  return g && marks.length ? { ...g, shapes: [...g.shapes, ...marks] } : g;
}

/** Start over with another board (or the first one). */
async function showBoard(a: Analysis): Promise<void> {
  cowork.forget();
  if (setupFlow.active) setupFlow.close();
  if (analysis) goTab("review");
  review.forget();
  camera = gone = null;
  loopScreen.clear();
  setupFlow.forget();
  selected = member = openNoteType = waiving = batchResult = null;
  waiveDraft.clear();
  lostMoves = [];
  view.visible.clear();
  view.active = null;
  view.rev = "";
  view.setFinding(null);
  view.setGhosts([]);
  moves.clear();
  stitch.forget();
  analysis = null;
  asking.refused = null;
  conn.board = a.board.path;
  await adopt(a);
  localStorage.setItem("emc.lastBoard", a.board.path);
  setSync("ok");
  showSwitched(null);
  await moves.load();
  renderAll();
  void refreshKiCad();
  void graded.refresh();
}

/** Findings gone and new between two analyses. */
function changed(before: Analysis | null, after: Analysis | null): string {
  const ids = (a: Analysis | null) => new Set(a?.findings.map((f) => f.id));
  const b = ids(before), n = ids(after);
  return `${plural([...b].filter((x) => !n.has(x)).length, "finding")} gone, ${[...n].filter((x) => !b.has(x)).length} new`;
}

/** The server's open board is not the one shown here: say so, and let nothing act on either. */
function showSwitched(s: Status | null) {
  const el = $("switched");
  el.hidden = !s;
  for (const behind of document.querySelectorAll<HTMLElement>(".viewport, .panel, .kline")) behind.inert = !!s;
  if (!s) return void setHtml(el, "");
  const mine = conn.board.split("/").pop()!;
  const other = s.path?.split("/").pop();
  const fresh = setHtml(el, `<div>
      <h2>${other ? `Another window opened ${esc(other)}` : "The advisor was restarted without a board"}</h2>
      <p>${other ? `The advisor works on one board at a time. This window still shows ${esc(mine)}, which is no longer checked against the file.` : `This window still shows ${esc(mine)}, which is no longer checked against the file.`}</p>
      <div class="row">${other ? `<button class="btn primary" data-sw="theirs">Show ${esc(other)} here too</button>` : ""}<button class="btn" data-sw="mine">Go back to ${esc(mine)}</button></div>
      ${other ? `<p class="small muted">Going back switches the other window's board too. Queued moves and skips wait for their board.</p>` : ""}
    </div>`);
  if (!fresh) return;
  el.querySelector('[data-sw="mine"]')!.addEventListener("click", () => openPath(conn.board));
  el.querySelector('[data-sw="theirs"]')?.addEventListener("click", () => loadCurrent());
}

/** Show whatever board the server has open. */
async function loadCurrent() {
  if (loading) return;
  loading = true;
  busy(true, "Loading the board…");
  try {
    conn.board = "";
    await showBoard(await api.analysis());
  } catch (e) {
    toast(`Could not load the board: ${(e as Error).message}`, "error");
  } finally {
    loading = false;
    busy(false);
  }
}
let loading = false; // a board is being opened: the poll waits

const STACKUP_LABEL: Record<string, [string, string]> = {
  ok: ["Stackup set", "good"],
  default_material: ["Thickness set, materials default", "warn"],
  placeholder: ["Placeholder stackup", "bad"],
  missing: ["No stackup", "bad"],
  two_layer_default: ["2-layer defaults", "good"],
  confirmed: ["Stackup confirmed", "good"],
};

function esc(s: string): string {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);
}

/** "1 move", "3 moves" */
function plural(n: number, one: string, many = one + "s"): string {
  return `${n} ${n === 1 ? one : many}`;
}

function fmtNum(v: number | null | undefined): string {
  if (v == null || !isFinite(v)) return "–";
  return Math.abs(v) >= 100 ? v.toFixed(0) : Math.abs(v) >= 10 ? v.toFixed(1) : v.toFixed(2).replace(/\.?0+$/, "");
}

function toast(msg: string, kind: "info" | "error" = "info") {
  const t = $("toast");
  t.textContent = msg;
  t.className = `toast ${kind}`;
  t.hidden = false;
  clearTimeout((t as any)._h);
  (t as any)._h = setTimeout(() => (t.hidden = true), kind === "error" ? 7000 : 3500);
}

function busy(on: boolean, text = "Analysing…") {
  $("busy").hidden = !on;
  $("busyText").textContent = text;
}

// ---- colour by net ----

let byNet = localStorage.getItem("emc.byNet") === "1";

/** On white. The layers lie on each other as in the dark picture, and one can be put in front. */
function applyNetColours() {
  if (!analysis || !view.board) return;
  const tint = byNet ? netTint(view.board, analysis.roles) : null;
  view.setTint(tint?.of ?? null);
  setHtml($("netKey"), tint ? tint.key.map((k) => `<span title="${esc(k.nets.map((n) => view.board!.nets[n]).join(", "))}"><i style="background:${k.colour}"></i>${esc(k.name)}</span>`).join("") + `<span><i style="background:${OTHER.track}"></i>all other nets</span>` : "");
}

function toggleNetColours() {
  byNet = !byNet;
  localStorage.setItem("emc.byNet", byNet ? "1" : "0");
  applyNetColours();
  renderLayerBar();
}

// ---- layer bar ---------------------------------------------------------------------

function renderLayerBar() {
  const bar = $("layerbar");
  if (!analysis) return void setHtml(bar, "");
  const layers = analysis.board.copper_layers;
  const html =
    layers
      .map((l) => {
        const on = view.visible.has(l);
        const act = view.active === l;
        const c = layerColor(l);
        return `<span class="layer ${on ? "on" : "off"} ${act ? "active" : ""}" style="--lc:${c}"><button class="eye" data-eye="${l}" title="${on ? "Hide" : "Show"} ${l}" aria-pressed="${on}">${eyeIcon(on)}</button><button class="lname" data-layer="${l}" title="${act ? `${l} is drawn on top and the others dimmed; click to draw all layers evenly` : `Make ${l} active: draw it on top and dim the others`}" aria-pressed="${act}"><i></i>${l}${act ? '<b class="act">active</b>' : ""}</button>${
          Object.keys(analysis!.planes[l]?.nets ?? {}).length
            ? `<button class="pbtn" data-pieces="${l}" title="Colour the ground and power pours on ${l} by what is joined (g)" aria-label="Plane pieces on ${l}" aria-pressed="${act && pieces.on}">${piecesIcon}</button>`
            : ""
        }</span>`;
      })
      .join("") +
    `<button class="layer bynet" role="switch" data-bynet="1" aria-checked="${byNet}" title="Colour by net (c): on white, ground green, every supply its own colour, signals grey. The hot-loop screen, nudging and plane pieces keep the dark picture"><i class="knob"></i>By net</button>` +
    `<span class="layer ${view.showZones ? "on" : "off"}"><button class="eye" data-zones="1" title="${view.showZones ? "Hide" : "Show"} zone fills" aria-pressed="${view.showZones}">${eyeIcon(view.showZones)}</button><span class="lname static">Fills</span></span>
     <button class="layer" data-fit="1" title="Fit board (double-click canvas)">Fit</button>`;
  if (!setHtml(bar, html)) return;
  bar.querySelectorAll<HTMLButtonElement>("button").forEach((b) =>
    b.addEventListener("click", () => {
      const l = b.dataset.layer;
      const eye = b.dataset.eye;
      if (b.dataset.fit) return view.fit();
      if (b.dataset.bynet) return toggleNetColours();
      if (b.dataset.pieces) return pieces.toggle(b.dataset.pieces);
      if (b.dataset.zones) view.showZones = !view.showZones;
      else if (l) {
        view.active = view.active === l ? null : l;
        view.visible.add(l);
      } else if (eye) {
        if (view.visible.has(eye)) view.visible.delete(eye);
        else view.visible.add(eye);
        if (view.active === eye && !view.visible.has(eye)) view.active = null;
      }
      pieces.sync();
      renderLayerBar();
      view.draw();
    }),
  );
}

const piecesIcon = '<svg viewBox="0 0 16 16" width="13" height="13" fill="currentColor" aria-hidden="true"><path d="M2 2h6v3L5 8H2zM10 2h4v8l-4-4zM2 10h4l3-3 5 5v2H2z"/></svg>';

function eyeIcon(open: boolean): string {
  const eye = '<path d="M1.5 8s2.5-4.5 6.5-4.5S14.5 8 14.5 8 12 12.5 8 12.5 1.5 8 1.5 8z"/><circle cx="8" cy="8" r="2"/>';
  return `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">${eye}${open ? "" : '<path d="M2.5 13.5l11-11"/>'}</svg>`;
}

// ---- setup / board summary ---------------------------------------------------------------

function renderSetup() {
  const el = $("setup");
  if (!analysis) return void setHtml(el, "");
  if (inUse(el, renderSetup)) return;
  const a = analysis;
  if (partsBoard !== a.board.name) {
    partsBoard = a.board.name;
    void refreshPartsLine().then(renderSetup);
  }
  const p = a.setup.progress;
  const [stLabel, stKind] = STACKUP_LABEL[a.stackup.status] ?? [a.stackup.status, "warn"];
  const roles = Object.values(a.roles);
  const counts: Record<string, number> = {};
  for (const r of roles) counts[r.role] = (counts[r.role] ?? 0) + 1;
  const roleChips = ["switch_node", "gate_drive", "clock", "rf", "fast_digital", "analog", "slow_digital", "power", "ground", "other"]
    .filter((r) => counts[r])
    .map((r) => `<span class="chip role-${r}">${ROLE_LABEL[r]} ${counts[r]}</span>`)
    .join("");
  const planes = Object.entries(a.planes)
    .map(([l, pl]) => {
      const top = Object.entries(pl.nets)
        .filter(([, f]) => f > 0.03)
        .slice(0, 3)
        .map(([n, f]) => `${esc(n.replace(/^\//, ""))} ${(f * 100).toFixed(0)}%`)
        .join(", ");
      return `<div class="plane"><i style="background:${layerColor(l)}"></i><b>${l}</b><span class="muted">${top || "no fills"}</span>${pl.is_plane ? '<span class="tag">plane</span>' : ""}</div>${pieces.summary(l)}`;
    })
    .join("");
  const outsideLeft = p.connectors_left + (p.enclosure_needed ? 1 : 0);
  const cables = a.cable_connectors.length ? a.cable_connectors.join(", ") : "none";
  const step = (s: Step, n: number, answered: boolean, title: string, known: string) => {
    const open = setupFlow.unsaved(s);
    const done = answered && !open;
    const detail = open ? "answers not saved yet" : known;
    return `<button class="srow" data-open-step="${s}"><span class="dot ${done ? "good" : "warn"}"></span><span class="snum">${n}</span>
      <span class="stitle"><b>${title}</b><span class="muted small">${detail}</span></span><span class="go">${done ? "Edit" : "Review"} ›</span></button>`;
  };
  const open = [p.roles_left, p.stackup_needed, outsideLeft].filter(Boolean).length;
  const html = `<h2>About this board</h2>
      <p class="muted small">${p.done ? "The checks use your answers." : open ? `${open} of 3 rest on guesses until you look at them.` : ""} ${a.board.counts.tracks} tracks, ${a.board.counts.vias} vias.</p>
      ${step("roles", 1, !p.roles_left, "Net roles", p.roles_left ? `${p.roles_left} of ${p.roles_total} to review` : "all confirmed")}
      ${step("stackup", 2, !p.stackup_needed, "Stackup", stLabel)}
      ${step("outside", 3, !outsideLeft, "Outside world", outsideLeft ? `${outsideLeft} to answer` : `cables: ${esc(cables)}${a.setup.enclosure !== "unknown" ? `, ${a.setup.enclosure} enclosure` : ""}`)}
      <button class="srow" data-parts="1" title="The ground via size and stitching capacitor the fixes are built from"><span class="dot ${partsLine ? "good" : "idle"}"></span><span class="snum">4</span>
        <span class="stitle"><b>Parts for fixes</b><span class="muted small">${esc(partsLine || "board's via, generic cap")}</span></span><span class="go">Pick ›</span></button>
      <button class="srow" data-fab="1" title="The fab whose published rules every fix must pass"><span class="dot ${a.fab.build ? "good" : "idle"}"></span><span class="snum">5</span>
        <span class="stitle"><b>Fab</b><span class="muted small">${esc(fabLine(a))}</span></span><span class="go">Pick ›</span></button>
      <details class="setup-block" ${planesOpen ? "open" : ""}>
        <summary><span class="dot ${stKind}"></span>Reference planes and roles</summary>
        <p>${esc(a.stackup.message)}</p>
        <div class="planes">${planes}</div>
        <div class="chips">${roleChips}</div>
      </details>
      ${notices(a) || leftOut(a) ? `<h3>About the file</h3>${notices(a)}${leftOut(a)}` : ""}`;
  if (!setHtml(el, html)) return;
  el.querySelector<HTMLDetailsElement>("details.setup-block")!.addEventListener("toggle", (e) => (planesOpen = (e.target as HTMLDetailsElement).open));
  el.querySelectorAll<HTMLButtonElement>("[data-piece-line]").forEach((b) => b.addEventListener("click", () => {
    if (!pieces.on || view.active !== b.dataset.pieceLine) pieces.toggle(b.dataset.pieceLine);
  }));
  el.querySelector<HTMLButtonElement>("[data-parts]")?.addEventListener("click", () => void openParts());
  el.querySelector<HTMLButtonElement>("[data-fab]")?.addEventListener("click", () => pickFab());
}
document.addEventListener("click", (e) => {
  const b = (e.target as HTMLElement).closest<HTMLElement>("[data-open-step], [data-note]"), n = b?.dataset.note;
  if (!b) return;
  if (b.dataset.openStep) return openSetup(b.dataset.openStep as Step);
  if (!openNotes.delete(n!)) openNotes.add(n!);
  renderSetup();
  renderProbNotes();
});

/** Guesses the main list rests on: they are asked in Setup, and counted there. */
function guessesBehindMain(a: Analysis): { step: Step; text: string }[] {
  const open = asking.above(); // asked right below: not worth a second line
  const asked = new Set(open.filter((q) => q.kind === "roles" || q.kind === "ground").flatMap((q) => q.nets));
  const askedRefs = new Set(open.filter((q) => q.kind === "connector").flatMap((q) => q.refs));
  const nets = new Map<string, number[]>(), conns = new Map<string, number[]>();
  const add = (m: Map<string, number[]>, k: string, n: number) => m.set(k, [...new Set([...(m.get(k) ?? []), n])]);
  ranked(a).forEach((row, i) => {
    for (const f of membersOf(a, row)) {
      for (const n of f.nets) {
        const x = a.roles[n];
        if (x && !asked.has(n) && !x.confirmed && x.confidence < 0.6 && x.role !== "ground" && x.role !== "power") add(nets, n, i + 1);
      }
      if (f.check === "connector" || f.check === "io_ground")
        for (const c of a.setup.connectors) if (!c.confirmed && !askedRefs.has(c.ref) && f.refs.includes(c.ref)) add(conns, c.ref, i + 1);
    }
  });
  const list = (m: Map<string, number[]>, name: (k: string) => string) => {
    const names = [...m.keys()].map(name);
    const where = [...new Set([...m.values()].flat())].sort((x, y) => x - y).map((n) => `#${n}`).join(", ");
    return `${names.slice(0, 2).join(", ")}${names.length > 2 ? ` and ${names.length - 2} more` : ""}`.concat(` (${where})`);
  };
  const out: { step: Step; text: string }[] = [];
  if (nets.size) out.push({ step: "roles", text: `Guessed net role behind the list: ${list(nets, (n) => a.roles[n].display || n)}` });
  if (conns.size) out.push({ step: "outside", text: `Is there a cable on ${list(conns, (c) => c)}?` });
  return out;
}

/** What was left out or assumed when the board was read. */
function leftOut(a: Analysis): string {
  const info = (a.warnings ?? []).filter((w) => w.severity === "info");
  return info.length
    ? `<div class="small muted sc-sub">Left out or assumed:</div><ul class="assume">${info.map((w) => `<li>${esc(w.message)}${w.action ? ` <span class="todo">${esc(w.action)}</span>` : ""}</li>`).join("")}</ul>`
    : "";
}
let planesOpen = false;
let openNotes = new Set<string>(); // notices unfolded, by code
let notesFor = ""; // the board they belong to: another board starts afresh

/** What stands above the list of problems: what is wrong with the file, as far as it bears on every problem. The rest is a line that leads to Setup. */
function renderProbNotes() {
  const el = $("probNotes"), a = analysis;
  if (!a) return void setHtml(el, "");
  if (inUse(el, renderProbNotes)) return;
  const asks = asking.above().length + guessesBehindMain(a).length, UP = ["kicad_too_old", "possible_isolation", "not_routed", "partly_routed", "parts_outside", "pours_outdated"];
  const all = warnings(a), more = all.filter((w) => w.severity === "warning" && !UP.includes(w.code)).length;
  const line = [asks ? `${plural(asks, "question")} could change this list` : "", more ? `${plural(more, "note")} about the file` : ""].filter(Boolean).join(", ");
  setHtml(el, notices(a, (w) => w.severity === "error" || UP.includes(w.code)) + (line ? `<button class="linkline" data-go="setup"><span>${line[0].toUpperCase()}${line.slice(1)}</span><span class="go">Setup ›</span></button>` : ""));
  const f = $("fabLine"), fab = ordering.line();
  setHtml(f, fab ? `<button class="linkline" data-go="order"><span class="dot ${fab.dot === "idle" ? "off" : fab.dot === "warn" ? "idle" : fab.dot}"></span><span>Fab limits: ${fab.line}</span><span class="go">Order ›</span></button>` : "");
}

type Notice = NonNullable<Analysis["warnings"]>[number];

/** What is wrong with the input. Errors in full; warnings cut to a line each for
 *  what and what to do until clicked (possible isolation starts unfolded). */
function notices(a: Analysis, which: (w: Notice) => boolean = () => true): string {
  if (notesFor !== a.board.path) {
    notesFor = a.board.path;
    openNotes = new Set(["possible_isolation"]);
  }
  const all = warnings(a).filter(which);
  const warn = all.filter((w) => w.severity === "warning");
  const text = (w: Notice) => `${esc(w.message)}${w.action ? ` <span class="todo">${esc(w.action)}</span>` : ""}`;
  const errors = all.filter((w) => w.severity === "error").map((w) => `<div class="banner bad" role="alert">${text(w)}</div>`);
  const rows = warn.map((w) => {
    const open = openNotes.has(w.code);
    return `<button class="note ${open ? "open" : ""}" data-note="${esc(w.code)}" aria-expanded="${open}" title="${open ? "Show less" : "Show all of it"}"><span class="ntext">${w.code === "kicad_too_old" ? "<b>Fixes and moves are off for this board.</b> " : ""}${esc(w.message)}</span>${w.action ? `<span class="ntext todo">${esc(w.action)}</span>` : ""}</button>`;
  });
  return errors.join("") + (rows.length ? `<div class="notes">${rows.join("")}</div>` : "");
}

function warnings(a: Analysis): Notice[] {
  // an open question says the same and takes the answer: it stands in for the warning
  const asked = new Set(asking.above().map((q) => q.kind));
  const all = (a.warnings ?? []).filter((w) => !(w.code === "possible_isolation" && asked.has("isolation")))
    .map((w) => {
      // confirmed already, for these same nets: the warning holds, but asks for nothing more
      const said = w.code === "possible_isolation" && a.questions?.answered.some((e) => e.kind === "isolation" && e.answer === "isolated" && e.nets.length && e.nets.every((n) => w.message.includes(a.roles[n]?.display || n)));
      return said ? { ...w, message: w.message.replace("; please confirm.", ". You answered that they must stay isolated.") } : w;
    });
  if (a.provisional && !asked.has("stackup")) all.push({ code: "provisional", severity: "warning", message: "The stackup is a placeholder, so height-based measures are withheld.", action: "Confirm the stackup to score them." });
  return all;
}

// ---- coverage: which checks could run ---------------------------------------------------------

const DID = { ran: "ran", partial: "partial", withheld: "withheld", failed: "failed" } as const;
let coverageOpen = false;

function renderCoverage() {
  const el = $("coverage");
  const checks = analysis?.coverage?.checks ?? [];
  if (!checks.length) return void setHtml(el, "");
  const n = (s: string) => checks.filter((c) => c.status === s).length;
  const parts = (Object.keys(DID) as (keyof typeof DID)[]).filter(n).map((s) => `${n(s)} ${DID[s]}`);
  const plain = checks.filter((c) => c.status === "ran" && !c.why.length);
  const rows = checks
    .filter((c) => !plain.includes(c))
    .map((c) => `<li><b>${esc(c.name)}</b> <span class="warn-text">${DID[c.status]}</span>${c.why.length ? `<div class="muted">${c.why.map(esc).join("; ")}</div>` : ""}</li>`)
    .join("") + (plain.length ? `<li><b>Ran:</b> ${plain.map((c) => esc(c.name)).join(", ")}</li>` : "");
  const fresh = setHtml(el, `<details ${coverageOpen ? "open" : ""}><summary>${plural(checks.length, "check")}: ${parts.join(", ")}</summary><ul class="cover">${rows}</ul></details>`);
  if (fresh) el.querySelector("details")!.addEventListener("toggle", (e) => (coverageOpen = (e.target as HTMLDetailsElement).open));
}

/** An empty main list: say what that rests on. It must not read as approval. */
function nothingFound(a: Analysis): string {
  const checks = a.coverage?.checks ?? [];
  const list = (s: string[], title: string) => {
    const by = new Map<string, string[]>(); // reason -> checks
    for (const c of checks.filter((x) => s.includes(x.status))) by.set(c.why.join("; "), [...(by.get(c.why.join("; ")) ?? []), c.name]);
    return by.size ? `<p><b>${title}</b> ${[...by].map(([why, names]) => `${names.map(esc).join(", ")}${why ? ` <span class="muted">(${esc(why)})</span>` : ""}`).join("; ")}.</p>` : "";
  };
  const put = a.findings.filter((f) => !f.merged_into && inMain(f) && !undecided(f)).length;
  const head = put ? `Nothing left here: you skipped or waived ${plural(put, "finding")}.` : `${a.lists?.empty?.text ?? "Nothing worth changing found by these checks"}.`;
  return `<li class="none"><p><b>${esc(head)}</b></p>
    ${list(["withheld", "failed"], "Not checked:")}${list(["partial"], "Checked only in part:")}
    <p class="muted">${esc(a.lists?.empty?.caveat ?? "This is not an approval. The checks see the layout only: not the schematic's choices, the cables, the enclosure or the firmware.")}</p></li>`;
}

// ---- fix parts: ground via size and stitching cap ---------------------------------------

let partsLine = "";
let partsBoard = "";

function describeParts(c: PartsChoice): string {
  const bits = [];
  if (c.gnd_via) bits.push(`via ${c.gnd_via.size}/${c.gnd_via.drill}`);
  if (c.stitch_cap) bits.push(`cap ${c.stitch_cap.value}`);
  return bits.join(" · ");
}

async function refreshPartsLine() {
  try {
    partsLine = describeParts((await partsApi.options()).chosen);
  } catch {
    partsLine = "";
  }
}

async function openParts() {
  const dlg = $("partsDialog") as HTMLDialogElement;
  dlg.innerHTML = `<div class="pd-body muted">Reading the board and its libraries…</div>`;
  dlg.showModal();
  let o;
  try {
    o = await partsApi.options();
  } catch (e) {
    dlg.innerHTML = `<div class="pd-body">Could not read parts: ${esc(String(e))}</div><div class="pd-foot"><button class="btn" data-close>Close</button></div>`;
    dlg.querySelector("[data-close]")!.addEventListener("click", () => dlg.close());
    return;
  }
  const chosenVia = o.chosen.gnd_via;
  const viaKey = (v: { size: number; drill: number }) => `${v.size}/${v.drill}`;
  const vias = o.vias
    .map((v, i) => {
      const on = chosenVia ? viaKey(chosenVia) === viaKey(v) : v.default;
      return `<label class="pd-opt"><input type="radio" name="via" value="${i}" ${on ? "checked" : ""}>
        <b>${v.size} / ${v.drill} mm</b><span class="muted small">${esc(v.sources.join(", "))}${v.count ? ` · ${v.count} on the board` : ""}${v.default ? " · board default" : ""}</span></label>`;
    })
    .join("");
  const cc = o.chosen.stitch_cap;
  const caps = o.caps
    .map((c, i) => {
      const on = cc && cc.lib_id === c.lib_id && cc.value === c.value && cc.footprint === c.footprint;
      return `<label class="pd-opt ${c.suits ? "" : "dim"}" data-q="${esc((c.value + " " + c.lib_id + " " + c.footprint).toLowerCase())}"><input type="radio" name="cap" value="${i}" ${on ? "checked" : ""}>
        <b>${esc(c.value)}</b>${c.size ? ` <span class="tag">${c.size}</span>` : ""}${c.suits ? ' <span class="tag good">suits</span>' : ""}
        <span class="muted small">${esc(c.lib_id || c.footprint.split(":").pop() || "")} · ${esc(c.source)}${c.used ? ` · used ${c.used}×` : ""}</span></label>`;
    })
    .join("");
  dlg.innerHTML = `
    <div class="pd-head"><b>Fix parts</b><span class="muted small">What proposed ground vias and stitching caps are built from. Kept for this board.</span></div>
    <div class="pd-body">
      <h4>Ground via</h4>
      <div class="pd-list">${vias || '<div class="muted">No via sizes found.</div>'}</div>
      <h4>Stitching capacitor <span class="muted small">10–100 nF in 0402 or smaller suits; from your project's libraries and board</span></h4>
      <input class="pd-filter" placeholder="Filter: 100n, 0402, C_…" />
      <div class="pd-list caps">
        <label class="pd-opt"><input type="radio" name="cap" value="-1" ${cc ? "" : "checked"}><b>No part</b><span class="muted small">generic advice: 10–100 nF, 0402 or smaller</span></label>
        ${caps}
      </div>
      ${o.caps_note ? `<div class="muted small">${esc(o.caps_note)}</div>` : ""}
    </div>
    <div class="pd-foot"><button class="btn" data-close>Cancel</button><button class="btn primary" data-save>Use these</button></div>`;
  const filter = dlg.querySelector<HTMLInputElement>(".pd-filter")!;
  filter.addEventListener("input", () => {
    const q = filter.value.trim().toLowerCase();
    dlg.querySelectorAll<HTMLElement>(".caps .pd-opt[data-q]").forEach((el) => (el.hidden = !!q && !el.dataset.q!.includes(q)));
  });
  dlg.querySelector("[data-close]")!.addEventListener("click", () => dlg.close());
  dlg.querySelector("[data-save]")!.addEventListener("click", async () => {
    const vi = Number(dlg.querySelector<HTMLInputElement>('input[name="via"]:checked')?.value ?? -1);
    const ci = Number(dlg.querySelector<HTMLInputElement>('input[name="cap"]:checked')?.value ?? -1);
    const v = o.vias[vi];
    const c = o.caps[ci];
    const choice: PartsChoice = {
      gnd_via: v && !v.default ? { size: v.size, drill: v.drill } : undefined,
      stitch_cap: c ? { lib_id: c.lib_id, value: c.value, footprint: c.footprint } : undefined,
    };
    dlg.innerHTML = `<div class="pd-body muted">Re-planning the fixes with these parts…</div>`;
    try {
      const res = (await partsApi.choose(choice)) as Analysis;
      partsLine = describeParts(choice);
      dlg.close();
      await adopt(res);
      toast("Fix parts saved; proposals re-planned with them.");
      renderAll();
    } catch (e) {
      dlg.innerHTML = `<div class="pd-body">Could not save: ${esc(String(e))}</div><div class="pd-foot"><button class="btn" data-close>Close</button></div>`;
      dlg.querySelector("[data-close]")!.addEventListener("click", () => dlg.close());
    }
  });
}

// ---- setup flow ------------------------------------------------------------------------

const setupFlow = new SetupFlow($("setupView"), view, {
  analysis: () => analysis,
  save: saveSetup,
  close: () => {
    $("setupView").hidden = true;
    $("setupHome").hidden = false;
    view.setFinding(onBoard());
    renderAll();
  },
  highlightNets: showNets,
});

/** These nets alone, with some of the board around them. */
function showNets(nets: string[]) {
    const b = view.netBounds(nets);
    // pad short nets so there is context around them
    const bbox = b ? [b[0] - 6, b[1] - 6, b[2] + 6, b[3] + 6] : null;
    view.setFinding({ nets, shapes: [], bbox } as unknown as Finding, true);
}

/** One of the three steps, in the tab Setup. */
function openSetup(step: Step, net = "") {
  goTab("setup", { from: here() ?? nav.from, step, net });
}

function setupStep(step: Step, net = "") {
  $("setupView").hidden = false;
  $("setupHome").hidden = true;
  $("v-setup").scrollTop = 0;
  setupFlow.open(step, net); // brings the net into view
}

async function saveSetup(patch: SetupPatch): Promise<boolean> {
  const before = analysis;
  const top = (a: Analysis | null) => a && mainList(a).map((f) => rowKey(a, f)).join();
  try {
    await adopt(await api.setup(patch));
    toast(`Saved. ${changed(before, analysis)}; ${top(before) === top(analysis) ? "the main list did not change" : "the main list changed"}.`);
    renderAll();
    setupFlow.refresh();
    return true;
  } catch (e) {
    toast(`Could not save: ${(e as Error).message}`, "error");
    return false;
  }
}

// ---- open questions ----------------------------------------------------------------------

let answering = false;
const asking = new QuestionBlock({
  esc,
  questions: () => analysis?.questions ?? null,
  shown: (id) => visibleFindings().some((f) => f.id === id),
  busy: () => answering,
  stale: () => sync === "stale",
});

function renderQuestions() {
  const el = $("questions");
  if (inUse(el, renderQuestions)) return;
  if (!setHtml(el, asking.html())) return;
  el.querySelector("details.qdone")?.addEventListener("toggle", (e) => (asking.openAnswers = (e.target as HTMLDetailsElement).open));
}

/** Keep an answer, or take it back (``answer`` null). The findings that come back already count it. */
async function answerQuestion(id: string, answer: string | null) {
  if (answering) return;
  answering = true;
  const changing = asking.changing;
  asking.changing = "";
  asking.refused = null;
  renderQuestions();
  renderFindings();
  try {
    await adopt(answer == null ? await api.unanswer(id) : await api.answer(id, answer));
    if (analysis?.questions?.effect) toast(`${answer == null ? "Answer taken back" : "Answer kept"}. ${analysis.questions.effect.text}`);
  } catch (e) {
    const why = (e as Error).message;
    // said where you answered, and the choices stay open there; a toast alone is gone before you look again
    asking.refused = { id, text: why.startsWith("This answer was not taken over") ? why : `Your answer was not kept: ${why}` };
    asking.changing = changing;
    if (answer == null || why.startsWith("your answer is saved")) (asking.refused = null), toast(why[0].toUpperCase() + why.slice(1), "error");
  }
  answering = false;
  renderAll();
}

/** Bring a question into view: on its finding's card, or in the block above. */
function goToQuestion(id: string) {
  if (id === "answers") asking.openAnswers = true;
  else asking.opened = id;
  const row = analysis?.findings.find((f) => f.id === analysis?.questions?.open.find((q) => q.id === id)?.waiting.find((x) => visibleFindings().some((v) => v.id === x)));
  if (id !== "answers" && row && asking.on(row)) select(row.id, true);
  else goTab("setup", { from: here() ?? nav.from });
  renderQuestions();
  const at = id === "answers" ? $("questions").querySelector(".qdone") : document.getElementById(`q-${id}`);
  at?.scrollIntoView({ block: "center" });
  at?.querySelector<HTMLElement>("button:not(:disabled), summary")?.focus({ preventScroll: true });
}

document.addEventListener("click", (e) => {
  const b = (e.target as HTMLElement).closest<HTMLElement>("[data-answer], [data-unanswer], [data-change], [data-goto], [data-qloop], [data-qshow], [data-qopen]");
  if (!b || !analysis) return;
  const d = b.dataset;
  const q = analysis.questions?.open.find((x) => x.id === (d.qloop ?? d.qshow));
  if (d.answer) void answerQuestion(d.q!, d.answer);
  else if (d.unanswer) void answerQuestion(d.unanswer, null);
  else if (d.goto) goToQuestion(d.goto);
  else if (d.qopen) (asking.opened = asking.opened === d.qopen ? "" : d.qopen), renderQuestions();
  else if (d.change) (asking.changing = asking.changing === d.change ? "" : d.change), renderQuestions();
  else if (d.qshow && q) showNets(q.nets);
  else if (d.qloop && q) showLoops(true, analysis.findings.find((f) => f.check === "hot_loop" && f.extra?.loop_id && q.waiting.includes(f.merged_into ?? f.id))?.extra?.loop_id as string | undefined);
});

// ---- stitching capacitors ----------------------------------------------------------------

const stitch: CapsBlock = new CapsBlock({
  esc,
  findings: () => analysis?.findings ?? [],
  name: (n) => analysis?.roles[n]?.display ?? n,
  off: () => tooOld() || (writing() ? `${writing()!.what} is still going on` : reanalysing || sync === "busy" ? "The board is being analysed again" : sync === "stale" || sync === "unreadable" ? "The board changed on disk; analyse it again first" : ""),
  ask,
  toast,
  pickPart: () => void openParts(),
  goTo: (id) => select(id, true),
  question: (net) => analysis?.questions?.open.find((q) => (q.kind === "roles" || q.kind === "ground") && q.nets.includes(net))?.id ?? null,
  sayRole: (net) => openSetup("roles", net),
  open: () => openIds(),
  openLoop: () => (loopScreen.active ? loopScreen.at : nav.tab !== "problems" ? null : ((analysis?.findings.find((f) => f.id === (member ?? selected) && f.check === "hot_loop")?.extra?.loop_id as string) ?? null)),
  goLoop: (id) => showLoops(true, id),
  changesOpen: () => nav.tab === "changes",
  canRaise: () => canRaise,
  soon: () => pollSoon(),
  changed: () => {
    renderCaps();
    renderFindings();
    loopScreen.render();
    if ((selected || gone) && nav.tab === "problems" && !cowork.showing) view.setFinding(onBoard());
  },
});

function renderCaps() {
  const el = $("capsWait"), added = $("capsAdded");
  if (!inUse(el, renderCaps)) setHtml(el, analysis ? stitch.waitingHtml() || (moves.dropped.length + lostMoves.length ? "" : `<p class="muted">Nothing.</p>`) : "");
  if (!inUse(added, renderCaps)) setHtml(added, analysis ? stitch.addedHtml() || `<p class="muted">None added yet.</p>` : "");
  renderKline();
  renderTabs();
  stitch.compare(); // asks only when another card or analysis is shown
}

/** The findings the open card is about: the one you picked, or its whole group. */
function openIds(): string[] {
  if (nav.tab !== "problems") return [];
  if (gone) return gone.group.map((f) => f.id);
  const row = analysis?.findings.find((f) => f.id === selected);
  return member ? [member] : row ? membersOf(analysis!, row).map((m) => m.id) : [];
}

/** Those of them that the board marks. */
function drawnIds(): string[] {
  const off = new Set(!member && !gone && analysis ? analysis.findings.filter((f) => f.entry && !undecided(f)).map((f) => f.id) : []);
  return openIds().filter((id) => !off.has(id));
}

// ---- findings list ---------------------------------------------------------------------

/** The density the slider of this fix shows. */
const slidAt = (f: Finding): number => (density?.id === f.id ? density.mm : f.preview?.density?.mm) as number;

function previewBlock(f: Finding): string {
  const p = f.preview!;
  const improved = p.after < p.before;
  const over = !!f.threshold && f.threshold > 0 && p.unit === f.metric_unit && f.metric_value > f.threshold && p.after > f.threshold;
  const fab = analysis!.fab.fab ?? "";
  const old = tooOld();
  const unplacedNote = (u: { reason: string }) =>
    p.kind === "return_via" ? `one signal via gets none: ${u.reason}` : u.reason;
  const notes = [
    ...new Set(p.vias.filter((v) => v.note).map((v) => v.note)),
    ...[...new Set(p.unplaced.map(unplacedNote))],
    ...(p.tracks.length ? [`${plural(p.tracks.length, "short ground track")}, ${p.tracks[0].width} mm, from the pad to its via where no ground pour joins them`] : []),
  ];
  const acc = f.decision === "accepted";
  const viaNote = p.vias.length
    ? ` <span class="muted small">(${p.vias[0].size}/${p.vias[0].drill} mm through all layers)</span>`
    : "";
  const v = p.variants[p.chosen];
  const outline = !!v?.edits.some((e) => e.outline.length); // else only the fill is cut, and the zone's outline stays
  const variantBlock = v
    ? `<div class="variants">
        ${p.variants.length > 1 || outline ? `<span class="seg-group">${p.variants
          .map((x, k) => `<button class="seg ${k === p.chosen ? "on" : ""}" data-act="variant" data-v="${k}" title="${esc(x.note)}">${esc(x.label)} ${x.width.toFixed(2)} mm</button>`)
          .join("")}<kbd>v</kbd></span>` : ""}
        ${!old && p.variants.some((x) => x.drc === "when_chosen") ? `<div class="muted small">Another width is checked when you choose it.</div>` : ""}
        <div class="muted small">${esc(v.note)}</div>
        <ul class="zones">${v.edits
          .map((e) => `<li><span class="muted">${esc(e.layer)} zone</span> ${fmtNum(e.old_area)} → <b>${fmtNum(e.new_area)}</b> mm² <span class="muted">(−${fmtNum(e.old_area - e.new_area)})</span></li>`)
          .join("")}</ul>
        <div class="muted small">${
          outline
            ? "Red hatch: copper that goes. Green: the zone's new outline. No copper is added, and every pad and via of the net keeps all the copper it had."
            : `Red hatch: the part of ${v.edits.length > 1 ? "these pours" : "this pour"} that makes room for the new via${p.vias.length === 1 ? "" : "s"}. The zone's outline stays as it is, so KiCad cuts the pour the same way when you refill it (B).`
        } A roll back puts the old copper back.</div>
      </div>`
    : "";
  return `<div class="preview">
      <div class="prow"><span class="label">Fix preview</span>${old ? `<span class="tag off">cannot be checked here</span>` : ruleTags(p.rules, fab)}</div>
      ${old ? `<div class="notrun"><b>Unchecked idea, not an offered fix.</b> ${esc(old)}</div>` : ruleNotes(p.rules, fab)}
      ${!old && !fab && p.drc === "passed" ? `<div class="muted small">Not checked against a fab. <button class="linkbtn" data-act="fab">Pick one…</button></div>` : ""}
      <div>${esc(p.summary)}${viaNote}</div>
      ${variantBlock}
      ${old ? "" : densityHtml(p, slidAt(f), !!density?.busy)}
      <div class="ba">
        <span class="muted">${esc(p.metric_name)}</span>
        <b class="before">${fmtNum(p.before)} ${esc(p.unit)}</b><span class="arrow">→</span><b class="${improved && !over ? "after" : over ? "warn-text" : ""}">${fmtNum(p.after)} ${esc(p.unit)}</b>
        ${p.also ? `<span class="muted">${esc(p.also.metric_name)} ${fmtNum(p.also.before)} → ${fmtNum(p.also.after)} ${esc(p.also.unit)}</span>` : ""}
        ${over ? `<span class="tag warn">still above ${fmtNum(f.threshold)}</span>` : ""}
        <span class="seg-group"><button class="seg ${showBefore ? "on" : ""}" data-act="before">Before</button><button class="seg ${showBefore ? "" : "on"}" data-act="after">After</button><kbd>b</kbd></span>
      </div>
      ${notes.length ? `<ul class="assume">${notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}
      <div class="capacts">
        ${old && !acc ? "" : `<button class="btn ${acc || slidAt(f) !== p.density?.mm ? "" : "primary"}" data-act="${acc ? "unaccept" : "accept"}" ${acc ? "" : slidAt(f) !== p.density?.mm ? `disabled title="Plan the density you picked first, or go back"` : p.drc === "passed" ? "" : `disabled title="${p.drc === "unavailable" ? "It could not be checked, so it cannot be accepted" : "Waiting for the check"}"`}>${acc ? "Do not write it" : "Accept this fix"} <kbd>a</kbd></button>`}
      </div>
    </div>`;
}

function waiveBox(id: string): string {
  return `<div class="waivebox">
      <label class="small muted" for="waiveReason">Why is this acceptable? Kept with the project for design review.</label>
      <div class="row"><input id="waiveReason" type="text" placeholder="e.g. edge rate is slow enough here" maxlength="300" value="${esc(waiveDraft.get(id) ?? "")}" />
      <button class="btn primary" data-act="waive-save">Waive</button><button class="btn" data-act="waive-cancel">Cancel</button></div>
    </div>`;
}

/** What the pending moves do to this finding's nets: length over a plane gap, first before to last after. */
function moveEffect(f: Finding): string {
  if (f.check !== "return_gap") return "";
  const rows: Record<string, { name: string; before: number; after: number }> = {};
  for (const m of moves.approved)
    for (const p of m.plane || [])
      if (f.nets.includes(p.net)) {
        const r = (rows[p.net] ??= { name: p.name, before: p.before ?? 0, after: p.after ?? 0 });
        r.after = p.after ?? 0;
      }
  const d = Object.values(rows).reduce((acc, r) => acc + (r.after - r.before), 0);
  if (Math.abs(d) < 0.05) return "";
  // the change the moves make, applied to this finding's own measure (it counts a little differently)
  const base = Number((f.extra?.gap_mm as number | undefined) ?? f.metric_value);
  const after = Math.max(0, base + d);
  return `<div class="effect"><span class="muted">With your moves:</span> length over a gap <b class="before">${fmtNum(base)}</b> → <b class="${d < 0 ? "after" : "warn-text"}">${fmtNum(after)} mm</b>
    <span class="muted small">${d < 0 ? "better" : "worse: undo with u"} · written with the batch</span></div>`;
}

/** The headline number. A reference change is ranked as if it added 2 mm of gap; say so instead of folding it in. */
function metricLine(f: Finding, big = false): string {
  const name = esc(f.metric_name), b = (x: string) => (big ? `<span class="big">${x}</span>` : `<b>${x}</b>`);
  if (f.extra?.not_measured && f.metric_value >= 99) return `${name}: ${esc(String(f.extra.not_measured))}`;
  const rc = f.extra?.reference_change;
  if (f.metric_unit === "mm" && f.metric_value >= 99) return `${name}: ${big ? `<b>none within 99 mm</b>` : "none within 99 mm"}`; // the checks stop counting there
  if (f.check === "return_gap" && rc) {
    const gap = Number(f.extra?.gap_mm ?? 0);
    return gap >= 0.05 ? `${b(`${fmtNum(gap)} mm`)} over a gap, and a reference change` : "reference change, no gap";
  }
  const t = f.threshold != null && f.threshold > 0 ? `${f.metric_value > f.threshold ? ", listed above " : ", limit "}${fmtNum(f.threshold)}${f.metric_unit ? ` ${esc(f.metric_unit)}` : ""}` : "";
  return `${b(`${fmtNum(f.metric_value)}${f.metric_unit ? ` ${esc(f.metric_unit)}` : ""}`)} ${name}${t}`;
}

const reading = (m: Finding) => (m.extra?.reference_change && m.extra?.gap_mm != null ? `${fmtNum(Number(m.extra.gap_mm))} mm + reference change` : !m.metric_unit ? "" : m.metric_unit === "mm" && m.metric_value >= 99 ? "none" : `${fmtNum(m.metric_value)} ${m.metric_unit}`);

/** The other findings of the same fault, with their numbers, in a line. */
function alsoLine(row: Finding, group: Finding[]): string {
  if (group.length < 2) return "";
  const lead = memberName(row, row);
  const rest = group.slice(1).map((m) => {
    const name = memberName(row, m);
    return `${name === lead ? esc(m.metric_name.split(" (")[0]) : esc(name)}${reading(m) ? ` <b>${esc(reading(m))}</b>` : ""}`;
  });
  return `<span class="also" title="${esc(row.group?.note ?? "")}">also ${rest.join(", ")}</span>`;
}

/** The tag of findings whose fix is in the batch: green only when every such fix passed. */
function batchTag(inBatch: Finding[]): string {
  const at = inBatch.map((m) => (tooOld() ? "unavailable" : (m.preview?.drc ?? "unavailable")));
  if (at.every((d) => d === "passed")) return `<span class="tag good">ready to write</span>`;
  return at.includes("unavailable") ? `<span class="tag off">to be written, not checked</span>` : `<span class="tag">to be written, checking…</span>`;
}

/** The findings of one fault, to look at one by one. */
function memberPicker(row: Finding, group: Finding[]): string {
  if (group.length < 2) return "";
  const line = (id: string, on: boolean, text: string) => `<button class="mem ${on ? "on" : ""}" data-member="${id}" aria-pressed="${on}">${text}</button>`;
  return `<details class="members" ${member || membersOpen ? "open" : ""} data-members><summary>One fault, seen ${group.length} times: look at one alone</summary>
    ${line("", !member, `<b>All ${group.length}</b>`)}
    ${group.map((m) => line(m.id, member === m.id, `<b>${esc(memberName(row, m))}</b> <span class="muted">${esc(m.metric_name.split(" (")[0])}</span> ${esc(reading(m))}${m.decision === "accepted" ? ` ${batchTag([m])}` : m.preview?.drc === "passed" ? ' <span class="tag fixtag">fix ready</span>' : ""}`)).join("")}</details>`;
}

/** What a row says about its fix. */
function badgeOf(group: Finding[]): string {
  const fixes = group.map((m) => m.preview).filter((p) => !!p);
  return group.some((m) => m.decision === "accepted")
    ? batchTag(group.filter((m) => m.decision === "accepted"))
    : fixes.length
      ? fixes.some((p) => p!.drc === "passed")
        ? `<span class="tag fixtag">fix ready</span>`
        : fixes.every((p) => p!.drc === "unavailable") || tooOld()
          ? `<span class="tag off">fix not checked</span>`
          : `<span class="tag">checking fix…</span>`
      : group.some(asking.on) || group.some(asking.held)
        ? `<span class="tag need">one question first</span>`
        : "";
}

function layerChips(group: Finding[]): string {
  const all = view.trackLayers(group.flatMap((m) => m.item_uuids)), layers = all.length ? all : [...new Set(group.flatMap((m) => m.layers))];
  return layers.map((l) => `<span class="tag lchip" title="${all.length ? `The traces of this problem are on ${esc(layers.join(" and "))}` : "Layer of this problem"}"><i style="background:${layerColor(l)}"></i>${esc(l)}</span>`).join("");
}

const guessed = (f: Finding) => (Math.round(f.confidence * 100) < 60 ? `<span class="tag lowconf" title="How sure the inputs are (net roles, assumed connectors). Confirm the board in Setup to raise it.">guessed inputs</span>` : "");

/** One problem in the list. ``n``: its place in the main list; 0 for a less important one. */
function problemRow(row: Finding, n: number): string {
  const group = membersOf(analysis!, row), parts = partsOf(analysis!, row);
  return `<li class="finding ${n ? "" : "isnote"}" data-id="${row.id}"><button class="row" data-problem="${row.id}">
      <span class="rank" ${n ? 'title="Place in the main list"' : ""}>${n || "·"}</span>
      <span class="ftitle"><span class="t">${esc(titleOf(analysis!, row))}</span>
        <span class="meta">${parts.length ? `<span class="metric">${parts.length} things here</span>` : `<span class="metric">${metricLine(row)}</span>${alsoLine(row, group)}`}${layerChips(group)}${wordTag(row)}${badgeOf(group)}${stitch.tag(group)}${guessed(row)}</span></span>
    </button></li>`;
}

function pageNav(id: string | null, at: number): string {
  const ids = visibleFindings().map((f) => f.id), to = (by: 1 | -1, text: string) => {
    const x = neighbour(ids, id, by, at);
    return `<button class="btn quiet" data-to="${x ?? ""}" ${x ? "" : "disabled"} aria-label="${text} problem">${text}</button>`;
  };
  return `<nav class="pnav"><button class="btn quiet" data-list>‹ All problems</button><span class="spacer"></span>${to(-1, "Previous")}${to(1, "Next")}</nav>`;
}

/** The page of a problem that is no longer found: how it ended, and what still has to be done for it. */
function gonePage(): string {
  const { group, at, unchecked } = gone!, f = group[0], was = f.metric_unit && f.metric_value < 99 ? ` It was ${fmtNum(f.metric_value)} ${esc(f.metric_unit)} (${esc(f.metric_name)}).` : "";
  const open = stitch.unfinished(group); // the job comes first until it is done
  return `${pageNav(null, at)}<h2>${esc(f.title)}</h2>
    ${open ? stitch.goneCard(group) : ""}
    ${unchecked
      ? `<div class="card dash"><b>Not checked any more.</b> The check behind it did not run on the board as it is now. That is not a pass.${was}</div>`
      : `<div class="card ok"><b>No longer in the list.</b> The checks do not find it on the board as it is now, with your answers.${was}</div>`}
    ${open ? "" : stitch.goneCard(group)}`;
}

/** What there is to do in KiCad and with the list, folded: today's next step stands above it. */
function moreBlock(f: Finding, row: Finding, first: string): string {
  const traces = view.trackLayers(f.item_uuids); // none: there is nothing to reroute
  const canMove = !tooOld() && f.item_uuids.length > 0 && ["return_gap", "edge_decap", "switch_node", "return_via"].includes(f.check);
  const tools = !f.item_uuids.length ? [] : [
    !kicadOff ? `<button class="btn" data-act="kicad" title="Select these items in KiCad and zoom to them">Show in KiCad <kbd>s</kbd></button>` : "",
    !kicadOff && traces.length && first !== "reroute" ? rerouteButton("") : "",
    !kicadOff && traces.length ? `<button class="btn" data-act="ripup" title="As Reroute, and the segments over a gap are taken up so KiCad's ratsnest shows what to route (Ctrl+Z in KiCad puts them back)">Take up and reroute <kbd>t</kbd></button>` : "",
    canMove ? `<button class="btn" data-act="move" title="Drag a trace sideways here, or a via (its trace ends follow), or nudge with the arrow keys">Nudge trace <kbd>m</kbd></button>` : "",
  ];
  return `<details class="fold" data-pfold="more" ${foldsOpen.has("more") || waiving === row.id ? "open" : ""}><summary>More: ${kicadOff ? "" : "show in KiCad, "}${canMove ? "nudge, " : ""}skip, waive</summary>
      <div class="capacts">${tools.join("")}<button class="btn" data-act="skip">Skip for now <kbd>x</kbd></button><button class="btn" data-act="waive">Waive with a reason… <kbd>w</kbd></button></div>
      ${kicadOff && f.item_uuids.length ? `<div class="small muted toolnote">${esc(kicadOff)}</div>` : ""}
      ${waiving === row.id ? waiveBox(row.id) : ""}</details>`;
}
const rerouteButton = (cls: string) => `<button class="btn ${cls}" data-act="reroute" title="KiCad zooms there, highlights the net, shows only its layers and the plane under it, and outlines the plane gaps on User.Comments; you route it, save, and the advisor checks it">Reroute in KiCad <kbd>r</kbd></button>`;
const foldsOpen = new Set<string>(); // which folds of the page are open: they stay so from problem to problem
let membersOpen = false;

/** Where a protection part could go. Marked in the picture; nothing here writes. */
function esdBlock(f: Finding): string {
  const e = f.esd_place;
  if (!e) return "";
  if (e.status === "see") return e.finding && analysis!.findings.some((x) => x.id === e.finding) ? `<div class="capacts"><button class="btn" data-problem="${esc(e.finding)}">See the place for one at ${esc(e.connector)}</button></div>` : "";
  const notes = [...(e.notes ?? []), e.ground_via_reason ?? ""].filter(Boolean);
  return `<div class="card ${e.status === "found" ? "" : "dash"}"><b>${e.status === "found" ? "A place for it, marked in the picture" : e.status === "no_room" ? "No place found" : e.status === "not_connected" ? "Nothing to protect" : "No place worked out"}</b><div>${esc(e.text ?? "")}</div>
    ${notes.length ? `<ul class="assume">${notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}</div>`;
}

/** The parts whose fix you still want, and that can go into the batch now or are in it. */
const wanted = (parts: Finding[]) => parts.filter((p) => undecided(p) && p.preview && p.preview.drc !== "unavailable");

/** What a part has to offer, in two words. */
function partTag(p: Finding): string {
  if (!undecided(p)) return `<span class="tag off">set aside</span>`;
  const d = p.preview?.drc;
  return badgeOf([p]) || (d ? "" : p.esd_place?.status === "found" ? `<span class="tag">place marked</span>` : `<span class="muted small">by hand</span>`);
}

/** The page of a connector with several things to do: its parts with a box each, and one button for the fixes among them. */
function entryPage(row: Finding, parts: Finding[]): string {
  const all = membersOf(analysis!, row), fixes = wanted(parts), kept = fixes.filter((p) => p.decision === "accepted");
  const open = fixes.filter((p) => p.decision !== "accepted"), waits = open.some((p) => p.preview!.drc !== "passed");
  const name = (p: Finding) => (faultOf(analysis!, p).length > 1 && p.group?.title) || p.title;
  return `${pageNav(row.id, -1)}<h2>${esc(titleOf(analysis!, row))}</h2>
    <div class="meta">${layerChips(all)}${badgeOf(all)}</div>
    ${wordBlock(row)}
    ${asking.card(row)}
    <div class="card"><ul class="eparts">${parts.map((p) => `<li class="${undecided(p) ? "" : "aside"}"><input type="checkbox" data-part="${p.id}" aria-label="${esc(name(p))}" ${undecided(p) ? "checked" : ""}/><button class="linkbtn" data-member="${p.id}">${esc(name(p))}</button>${partTag(p)}</li>`).join("")}</ul>
      <div class="capacts">${open.length ? `<button class="btn primary" data-act="accept-parts" ${waits ? 'disabled title="Waiting for the check"' : ""}>Accept ${plural(open.length, "fix", "fixes")} <kbd>a</kbd></button>` : ""}${kept.length ? `<button class="btn" data-act="unaccept-parts">${open.length ? `Do not write the ${kept.length} accepted` : `Do not write ${kept.length > 1 ? "them" : "it"}`}</button>` : ""}
        <span class="muted small">Untick what you do not want; the rest stays.</span></div></div>
    ${moreBlock(together(all), row, "")}`;
}

/** The page of one problem: its number, one next step, and the rest folded. */
function problemPage(row: Finding, n: number): string {
  const group = membersOf(analysis!, row), parts = partsOf(analysis!, row);
  if (parts.length && !member) return entryPage(row, parts);
  const f = group.find((m) => m.id === member) || row; // what the page is about
  const step = f.check === "hot_loop" ? loopScreen.cardStep(f) : "";
  const toConfirm = /data-act="loop"/.test(step); // the box has the button then
  const held = asking.held(f) && !step;
  // a stitching capacitor and the advice to add one are one box
  const label = f.fix_kind === "flag" ? "What to do" : "Suggested fix";
  const caps = !step ? stitch.card(member ? [f] : group, { fix: f.preview || held ? "" : f.fix, label, note: !n, held: held ? f : null }) : "";
  const reroute = !kicadOff && view.trackLayers(f.item_uuids).length > 0;
  const plain = !f.preview && !step && !held && !caps;
  const advice = plain ? `<div class="fix plain"><span class="label">${label}</span>${esc(f.fix)}${reroute ? `<div class="capacts">${rerouteButton("primary")}</div>` : ""}</div>` : "";
  const loop = f.check === "hot_loop" && f.extra?.loop_id;
  const conf = Math.round(f.confidence * 100), roles = guessedHere(f);
  return `${pageNav(row.id, -1)}${parts.length ? `<button class="btn quiet" data-member="">‹ All ${parts.length} at ${esc(row.entry!.connector!)}</button>` : ""}<h2>${esc(parts.length ? f.title : row.title)}</h2>
    ${member && !parts.length ? `<div class="mtitle">${esc(f.title)}</div>` : ""}
    <p class="pnum">${metricLine(f, true)}</p>
    <div class="meta">${member ? "" : alsoLine(row, group)}${layerChips(member ? [f] : group)}${badgeOf(member ? [f] : group)}${guessed(f)}</div>
    ${wordBlock(row)}
    ${parts.length ? "" : memberPicker(row, group)}
    ${asking.card(row)}
    ${loop ? `<div class="loopref small"><span>${f.extra!.loop === "confirmed" || loopScreen.yours(loop as string) ? "You confirmed this path." : f.extra!.loop === "note" ? "You said its length is fine." : f.extra!.loop === "estimate" ? "No path was found: this is an estimate." : "The tool guessed this path."}</span>${toConfirm ? "" : `<button class="btn" data-act="loop">Check the loop <kbd>l</kbd></button>`}</div>` : ""}
    ${!step ? stitch.steps(member ? [f] : group) : ""}
    ${moveEffect(f)}
    ${f.preview ? previewBlock(f) : step ? step : held ? asking.waits(f, row) : advice}
    ${caps}
    ${esdBlock(f)}
    ${roles ? `<button class="linkline" data-open-step="roles"><span>${esc(roles)}</span><span class="go">Check ›</span></button>` : ""}
    <details class="fold" data-pfold="why" ${foldsOpen.has("why") ? "open" : ""}><summary>Why this matters</summary>
      <p class="expl">${esc(f.explanation)}</p>
      ${f.assumptions.length ? `<ul class="assume">${f.assumptions.map((a) => `<li>${esc(a)}</li>`).join("")}</ul>` : ""}
      <p class="muted small" title="${esc(f.check_title)}: ${esc(f.rank_note)}">${row.list_reason ? `${n ? "Listed because" : "Less important because"}: ${esc(row.list_reason)}` : esc(f.check_title)}. Inputs ${conf}% sure.</p></details>
    ${moreBlock(f, row, plain && reroute ? "reroute" : "")}`;
}

/** The guessed net roles this problem rests on, if any. */
function guessedHere(f: Finding): string {
  const a = analysis!, nets = f.nets.filter((n) => { const x = a.roles[n]; return x && !x.confirmed && x.confidence < 0.6 && x.role !== "ground" && x.role !== "power"; });
  return nets.length ? `Guessed: ${nets.slice(0, 2).map((n) => `${a.roles[n].display || n} is ${ROLE_LABEL[a.roles[n].role] ?? a.roles[n].role}`).join(", ")}${nets.length > 2 ? ` and ${nets.length - 2} more` : ""}` : "";
}

/** The rows of the list, in order: the main list, then the less important ones of the type you opened. */
function visibleFindings(): Finding[] {
  if (!analysis) return [];
  const r = rows(analysis);
  return [...r.up, ...r.look, ...(lowOpen || r.low.some((f) => f.id === selected) ? r.low : []), ...(noteTypes(analysis, r.notes).find((t) => t.type === openNoteType)?.findings ?? [])];
}

function renderDismissed() {
  const el = $("dismissed");
  if (!analysis) return void setHtml(el, "");
  if (inUse(el, renderDismissed)) return;
  const gone = analysis.findings.filter((f) => !undecided(f) && !(f.merged_into && !undecided(analysis!.findings.find((x) => x.id === f.merged_into) ?? f)));
  if (!gone.length) return void setHtml(el, "");
  const waived = gone.filter((f) => f.decision === "waived").length;
  const html = `<details class="dismissed" ${showDismissed ? "open" : ""}>
      <summary>${waived ? `${waived} waived` : ""}${waived && gone.length - waived ? " · " : ""}${gone.length - waived ? `${gone.length - waived} skipped` : ""}</summary>
      <ul>${gone
        .map(
          (f) => `<li data-id="${f.id}"><div><b>${esc(f.title)}</b>
          <div class="muted small">${f.decision === "waived" ? `Waived: “${esc(f.waiver!.reason)}” · ${new Date(f.waiver!.at * 1000).toLocaleDateString()}` : "Skipped for now, until you restore it or the advisor is restarted."}</div></div>
          <button class="btn" data-undo="${f.decision === "waived" ? "unwaive" : "unskip"}">Restore</button></li>`,
        )
        .join("")}</ul>
    </details>`;
  if (!setHtml(el, html)) return;
  el.querySelector("details")!.addEventListener("toggle", (e) => (showDismissed = (e.target as HTMLDetailsElement).open));
  el.querySelectorAll<HTMLButtonElement>("[data-undo]").forEach((b) =>
    b.addEventListener("click", () => decideOn(b.closest("li")!.dataset.id!, b.dataset.undo!)),
  );
}

function updateGhosts() {
  if (!analysis || loopScreen.active) return view.setGhosts([]);
  const g: BoardView["ghosts"] = [];
  const tracks: BoardView["ghostTracks"] = [];
  const trims: BoardView["trims"] = [], shown = new Set(openIds());
  for (const f of analysis.findings) {
    if (!f.preview) continue;
    const accepted = f.decision === "accepted";
    const isSel = !gone && !sketch && shown.has(f.id) && (undecided(f) || f.id === (member ?? selected));
    if (!accepted && !isSel) continue;
    if (isSel && showBefore) continue;
    const p = f.preview;
    if (isSel && p.density && slidAt(f) !== p.density.mm) for (const v of scoreAt(p, slidAt(f)).vias) g.push({ ...v, accepted: false });
    else for (const v of p.vias) g.push({ at: v.at, size: v.size, drill: v.drill, accepted, note: v.note });
    for (const t of p.tracks) tracks.push({ start: t.start, end: t.end, width: t.width, accepted });
    const v = p.variants[p.chosen];
    if (v) for (const e of v.edits) trims.push({ fill: e.fill, removed: e.removed, outline: e.outline, accepted });
  }
  if (!showBefore && !sketch) {
    const c = stitch.copper(drawnIds());
    for (const v of c.vias) g.push({ at: v.at, size: v.size, drill: v.drill, accepted: false });
    for (const t of c.tracks) tracks.push({ ...t, accepted: false });
  }
  view.setGhosts(g, tracks, trims);
}

async function chooseVariant(f: Finding, k: number) {
  if (!f.preview || !f.preview.variants.length) return;
  const n = f.preview.variants.length;
  k = ((k % n) + n) % n;
  try {
    await adopt(await api.decide(f.id, "choose", "", k));
    showBefore = false;
    renderFindings();
    renderBatchBar();
    updateGhosts();
  } catch (e) {
    toast(String(e), "error");
  }
}

async function planDensity(f: Finding) {
  if (density?.id !== f.id || density.busy) return;
  const now = density;
  now.busy = true;
  renderFindings();
  try {
    await adopt(await api.chooseDensity(f.id, now.mm));
    if (density === now) density = null;
  } catch (e) {
    now.busy = false; // the slider stays where it was put
    toast(String(e), "error");
  }
  renderAll();
}

/** ``ids``: what is decided together, if that is not just this finding or its whole fault. */
async function decideOn(id: string, action: string, reason = "", ids: string[] | null = null) {
  try {
    const f = analysis?.findings.find((x) => x.id === id);
    const place = visibleFindings().findIndex((x) => x.id === id);
    // one fault is skipped, waived and restored whole; a fix belongs to one of its findings
    const whole = ids ?? (f && !f.merged_into && /skip|waive/.test(action) ? faultOf(analysis!, f).map((m) => m.id) : []);
    const rest = f ? partsOf(analysis!, f).filter((p) => p.id !== id) : [];
    const onEntry = !!f && partsOf(analysis!, f).length > 0 && !(ids && /skip|waive/.test(action)); // one part: its entry stays open
    await adopt(await api.decide(id, action, reason, null, whole));
    if (!analysis) return;
    if (action === "waive") waiveDraft.delete(waiving ?? id), (waiving = null);
    const msg: Record<string, string> = {
      accept: `Kept for writing. ${plural(analysis.batch.items.length, "fix", "fixes")}, ${counts(analysis.batch)} in Changes so far.`,
      unaccept: "It will not be written.",
      skip: "Skipped for now. Restore it at the end of the list.",
      unskip: "Restored.",
      waive: "Waived, with your reason kept in the project file.",
      unwaive: "Waiver removed.",
    };
    toast(msg[action] ?? "Saved.");
    if ((action === "skip" || action === "waive") && onEntry) {
      member = null; // back to the entry, for its other parts
      selected = rowOf(analysis, rest[0]?.id ?? id)?.id ?? null;
      view.setFinding(onBoard());
    } else if ((action === "skip" || action === "waive") && f && selected === f.id) {
      // move on to the next finding, like a review queue
      const list = visibleFindings();
      const next = list[Math.min(Math.max(place, 0), list.length - 1)] ?? null;
      selected = next?.id ?? null;
      member = null;
      view.setFinding(onBoard(), true);
    }
    renderAll();
  } catch (e) {
    toast(`Could not save: ${(e as Error).message}`, "error");
  }
}

function renderFindings() {
  const list = $("findings"), page = $("probPage"), a = analysis;
  const row = a && selected ? (a.findings.find((f) => f.id === selected) ?? null) : null, paged = !!row || (!!a && !!gone);
  if (a && paged && inUse(page, renderFindings, !waiving)) return; // a waiver being typed holds the page still
  if (!page.hidden !== paged) {
    if (paged) listTop = $("v-problems").scrollTop;
    page.hidden = !paged;
    $("probList").hidden = paged;
    $("v-problems").scrollTop = paged ? 0 : listTop;
  }
  if (!a) {
    setHtml(list, "");
    renderCoverage();
    return;
  }
  const main = ranked(a);
  if (paged) {
    const fresh = setHtml(page, row ? problemPage(row, main.indexOf(row) + 1) : gonePage());
    if (fresh) bindWaiver();
    if (shownPage !== (selected ?? "gone")) $("v-problems").scrollTop = 0; // another problem starts at its top
    shownPage = selected ?? "gone";
  } else shownPage = "";
  if (!inUse(list, renderFindings)) {
    const { up, look, low, notes } = rows(a), types = noteTypes(a, notes), nNotes = types.reduce((n, t) => n + t.findings.length, 0);
    if (!types.some((t) => t.type === openNoteType)) openNoteType = null;
    const open = types.find((t) => t.type === openNoteType);
    $("count").textContent = up.length ? "Look at these first" : "Problems";
    const notesHtml = nNotes
      ? `<li class="notehead"><h3>Less important <span class="muted">${nNotes}, each says why it is not above</span></h3>
        <div class="ntypes">${types.map((t) => `<button class="ntype" data-notes="${t.type}" aria-expanded="${t === open}">${esc(t.title)} <b>${t.findings.length}</b></button>`).join("")}</div></li>`
      : "";
    const lookHtml = look.length ? `<li class="notehead"><h3>Claude would look at ${look.length === 1 ? "this" : "these"} too <span class="muted">${look.length}, ranked low by the rules</span></h3></li>${look.map((f) => problemRow(f, 0)).join("")}` : "";
    const lowHtml = low.length ? `<li class="notehead"><button class="lowhead" data-low aria-expanded="${lowOpen}"><h3>Claude would skip ${low.length === 1 ? "this" : "these"} <span class="muted">${low.length} of the main list</span></h3><span class="go">${lowOpen ? "Hide" : "Show"}</span></button></li>${lowOpen ? low.map((f, i) => problemRow(f, up.length + i + 1)).join("") : ""}` : "";
    setHtml(list, (up.length ? up.map((f, i) => problemRow(f, i + 1)).join("") : low.length ? `<li class="notehead muted">Nothing in the main list that Claude would act on. That is not an approval.</li>` : nothingFound(a)) + lookHtml + lowHtml + notesHtml + (open ? open.findings.map((f) => problemRow(f, 0)).join("") : ""));
  }
  renderCoverage();
  renderDismissed();
  renderBatchBar();
  renderProbNotes();
  updateGhosts();
}
let listTop = 0; // how far the list was scrolled when you opened a problem
let shownPage = ""; // the problem whose page is drawn

function openWaiver(id: string) {
  waiving = id;
  renderFindings();
  $("waiveReason")?.focus();
}

$("findings").addEventListener("click", (e) => {
  if ((e.target as HTMLElement).closest("[data-low]")) return (lowOpen = !lowOpen), renderFindings();
  const b = (e.target as HTMLElement).closest<HTMLElement>("[data-notes]");
  if (b) (openNoteType = openNoteType === b.dataset.notes ? null : b.dataset.notes!), renderFindings();
});
document.addEventListener("click", (e) => {
  const b = (e.target as HTMLElement).closest<HTMLElement>("[data-problem]");
  if (b) openProblem(b.dataset.problem!);
});
$("probPage").addEventListener("toggle", (e) => {
  const d = e.target as HTMLDetailsElement, k = d.dataset.pfold;
  if (k) d.open ? foldsOpen.add(k) : foldsOpen.delete(k);
  else if (d.hasAttribute("data-members")) membersOpen = d.open;
}, true);
$("probPage").addEventListener("click", (e) => {
  const b = (e.target as HTMLElement).closest<HTMLButtonElement>("button");
  if (!b || b.disabled) return;
  const d = b.dataset;
  if (d.list != null) {
    const was = selected;
    select(null);
    document.querySelector<HTMLElement>(`#findings [data-problem="${CSS.escape(was ?? "")}"]`)?.focus({ preventScroll: true });
    return;
  }
  if (d.to) return openProblem(d.to);
  if (d.airev) return samePlace(() => (goTab("review", { from: selected }), review.select(d.airev!, false)));
  if (d.raise != null && selected) return void review.raise(selected, !!d.raise);
  if (d.sketch != null) {
    sketch = (d.sketch || null) as Side | null;
    const b = onBoard();
    view.setFinding(b, !!b?.bbox && !view.sees(b.bbox));
    updateGhosts();
    return renderFindings();
  }
  if (d.member != null) {
    member = d.member || null;
    showBefore = false;
    view.setFinding(onBoard(), true);
    return renderFindings();
  }
  const act = d.act, row = analysis?.findings.find((x) => x.id === selected), f = current();
  if (!act) return;
  if (!f || !row) return toast("This problem is no longer in the analysis: the board has changed.", "error");
  if (act === "loop") showLoops(true, f.extra?.loop_id as string);
  else if (act === "loopat") showLoops(true, d.v);
  else if (act === "loopmove") showLoops(true, f.extra?.loop_id as string, moveOf(f.extra?.step as NextStep) ?? undefined);
  else if (act === "move") moves.setTool("move"); // the problem is already framed: keep the view
  else if (act === "roles") openSetup("roles");
  else if (act === "fab") pickFab();
  else if (act === "kicad") void showInKiCad(member ? f : onBoard() ?? f);
  else if (act === "reroute" || act === "ripup") void rerouteInKiCad({ finding: f, ripUp: act === "ripup" });
  else if (act === "variant") void chooseVariant(f, Number(d.v));
  else if (act === "density") void planDensity(f);
  else if (act === "density-back") (density = null), updateGhosts(), renderFindings();
  else if (act === "before" || act === "after") {
    showBefore = act === "before";
    updateGhosts();
    renderFindings();
  } else if (act === "waive") openWaiver(row.id);
  else if (act === "waive-cancel") {
    waiveDraft.delete(row.id);
    waiving = null;
    renderFindings();
  } else if (act === "waive-save") {
    const reason = $<HTMLInputElement>("waiveReason").value.trim();
    if (!reason) return toast("A waiver needs a short reason.", "error");
    void setAside(row, "waive", reason);
  } else if (act === "accept-parts" || act === "unaccept-parts") decideParts(row, act === "accept-parts" ? "accept" : "unaccept");
  else if (act === "skip") void setAside(row, "skip");
  else void decideOn(f.id, act);
});
$("probPage").addEventListener("input", (e) => {
  const at = e.target as HTMLInputElement, f = current(), p = f?.preview;
  if (at.id !== "densityIn" || !f || !p?.density) return;
  const mm = p.density.rule - Number(at.value);
  density = mm === p.density.mm ? null : { id: f.id, mm };
  showBefore = false;
  $("densityScore").innerHTML = scoreHtml(p, mm); // only this while it is dragged; the rest follows on release
  updateGhosts();
});
$("probPage").addEventListener("change", (e) => {
  if ((e.target as HTMLElement).id === "densityIn") return renderFindings();
  const box = e.target as HTMLInputElement;
  if (box.dataset.part) void decideOn(box.dataset.part, box.checked ? "unskip" : "skip");
});

/** Skip or waive the open problem: one part of a connector's entry if its page is open, else all of them. */
function setAside(row: Finding, action: string, reason = ""): Promise<void> {
  const parts = partsOf(analysis!, row);
  if (!parts.length) return decideOn(row.id, action, reason);
  return member ? decideOn(member, action, reason) : decideOn(row.id, action, reason, membersOf(analysis!, row).map((m) => m.id));
}

/** The fixes of a connector's entry, into the batch or out of it in one go. */
function decideParts(row: Finding, action: "accept" | "unaccept") {
  const some = wanted(partsOf(analysis!, row)).filter((p) => (p.decision === "accepted") === (action === "unaccept"));
  if (some.length && (action === "unaccept" || some.every((p) => p.preview!.drc === "passed"))) void decideOn(some[0].id, action, "", some.map((p) => p.id));
}

/** A problem's page, from its row or from Previous and Next; the keyboard goes along. */
function openProblem(id: string) {
  select(id, true);
  $("v-problems").focus({ preventScroll: true });
}

function bindWaiver() {
  const box = document.getElementById("waiveReason") as HTMLInputElement | null, press = (act: string) => document.querySelector<HTMLButtonElement>(`#probPage [data-act="${act}"]`)!.click();
  box?.addEventListener("input", () => waiving && waiveDraft.set(waiving, box.value));
  box?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") press("waive-save");
    if (e.key === "Escape") press("waive-cancel");
  });
}

function select(id: string | null, zoom = false) {
  const row = analysis ? rowOf(analysis, id) : null;
  if (row && nav.tab !== "problems") goTab("problems");
  gone = null;
  if (row?.id !== selected) {
    showBefore = false;
    sketch = null;
    waiving = null;
  }
  selected = row?.id ?? null;
  member = row && id !== row.id ? id : null; // asked for one of a group: open the group at it
  if (row && !inMain(row)) openNoteType = typeOf(analysis!, row);
  if (nav.tab === "problems") view.setFinding(onBoard(), zoom);
  renderFindings();
  renderCaps(); // an open page tells how its job ended, a closed one leaves it to Changes
  changes.render();
}

// ---- hand-off: reroute in KiCad, pick the result up when it is saved --------------------------

type HandoffState = { label: string; check?: string; key?: string; metric?: number; area?: number; unit?: string; r: Handoff; result?: string; good?: boolean };
let handoff: HandoffState | null = null;

let kicadOff = "Checking whether KiCad has this board open…"; // why KiCad cannot act on this board; "" if it can

/** KiCad hand-offs act on the board KiCad has open: refuse when it has none, or another one. */
function kicadCannot(): boolean {
  if (kicadOff) toast(kicadOff, "error");
  return !!kicadOff;
}

/** A question whose default answer is no: Enter, Escape and stray letters all cancel. */
function ask(question: string, yes: string): Promise<boolean> {
  const dlg = document.createElement("dialog");
  dlg.innerHTML = `<form method="dialog" class="dlg"><div>${question}</div>
    <div class="row end"><button class="btn" value="" autofocus>Cancel</button><button class="btn primary" value="yes">${esc(yes)}</button></div></form>`;
  document.body.append(dlg);
  dlg.showModal();
  return new Promise((done) =>
    dlg.addEventListener("close", () => {
      dlg.remove();
      done(dlg.returnValue === "yes");
    }),
  );
}

async function rerouteInKiCad(o: { finding?: Finding; uuids?: string[]; ripUp: boolean; label?: string; byKey?: boolean }) {
  if (kicadCannot()) return;
  // one stray key must not take copper off the board that is open in KiCad
  if (o.ripUp && o.byKey && !(await ask(`<b>Take up ${o.finding ? `the traces of “${esc(o.finding.title)}”` : "this trace segment"} in KiCad?</b><p class="muted">The segments are removed from the board open in KiCad, ready to route again. Undo in KiCad puts them back.</p>`, "Take up & reroute")))
    return;
  toast("Asking KiCad…");
  try {
    const r = await api.kicadHandoff({ finding_id: o.finding?.id, uuids: o.uuids, rip_up: o.ripUp });
    handoff = {
      label: o.finding ? o.finding.title : o.label ?? `${r.net} segment`,
      check: o.finding?.check,
      key: o.finding?.key,
      metric: o.finding?.metric_value,
      area: o.finding?.extra?.far_mm2 as number | undefined,
      unit: o.finding?.metric_unit,
      r,
    };
    $("toast").hidden = true;
    renderHandoff();
  } catch (e) {
    toast((e as Error).message, "error");
  }
  refreshKiCad();
}

function renderHandoff() {
  const el = $("handoffBar");
  if (!handoff) {
    el.hidden = true;
    return;
  }
  const h = handoff;
  el.hidden = false;
  el.classList.toggle("done", !!h.good);
  const guide = h.r.guide_lines ? "the plane gaps under it are outlined on <b>User.Comments</b>" : "it has no plane gap under it";
  const view = h.r.shown?.length
    ? ` KiCad shows only ${h.r.shown.map((l) => `<b>${esc(l)}</b>`).join(", ")}${h.r.highlighted ? `, with ${esc(h.r.net)} highlighted` : ""}.`
    : h.r.highlighted ? ` ${esc(h.r.net)} is highlighted in KiCad.` : "";
  const steps = `<div class="small">${esc(h.r.net)} on ${esc(h.r.layer)} (now KiCad's active layer); ${guide}.${view}
       ${h.r.ripped_up && !h.r.ripped ? `No segment crosses a gap, so nothing was taken up: it is framed in KiCad.` : h.r.ripped_up ? `${plural(h.r.ripped, "segment")}, ${h.r.length} mm, taken up: route the ratsnest with <kbd>X</kbd>; <kbd>Ctrl+Z</kbd> in KiCad puts them back.` : `Route a new path with <kbd>X</kbd> and delete the old one, or drag it with <kbd>D</kbd>.`}
       Save with <kbd>Ctrl+S</kbd> and the advisor checks the result.${h.r.front?.text ? ` ${esc(h.r.front.text)}` : ""}</div>`;
  const buttons = h.good
    ? `${h.r.guide_lines ? `<button class="btn primary" data-h="clear-save">Remove the guide and save in KiCad</button>` : ""}<button class="btn" data-h="close" title="Put KiCad's layers back and clear the highlight">Done</button>`
    : `${h.r.guide_lines ? `<button class="btn" data-h="clear">Remove the guide</button>` : ""}<button class="btn" data-h="close" title="Put KiCad's layers back and clear the highlight">Close</button>`;
  el.innerHTML = `<div><b>${h.good ? "Rerouted in KiCad" : "Rerouting in KiCad"}:</b> ${esc(h.label)}</div>
    ${h.result ? `<div>${h.result}</div>` : ""}
    ${h.good ? "" : steps}
    <div class="row">${buttons}</div>`;
  el.querySelectorAll<HTMLButtonElement>("[data-h]").forEach((b) =>
    b.addEventListener("click", async () => {
      const k = b.dataset.h!;
      if (k === "close") {
        handoff = null;
        renderHandoff();
        return api.kicadRestoreView().catch(() => {});
      }
      try {
        const r = await api.kicadClearGuides(k === "clear-save");
        if (k === "clear-save") await api.kicadRestoreView().catch(() => {});
        toast(`Removed ${plural(r.removed, "guide line")} in KiCad${r.saved ? " and saved" : ""}.`);
        if (handoff) handoff.r.guide_lines = 0;
        if (k === "clear-save") handoff = null;
        renderHandoff();
      } catch (e) {
        toast((e as Error).message, "error");
      }
    }),
  );
}

/** After each re-analysis (you saved in KiCad): how is the handed-off finding doing? */
function handoffResult() {
  if (!handoff || !analysis) return;
  const h = handoff;
  if (h.check && h.key) {
    const f = analysis.findings.find((x) => x.check === h.check && x.key === h.key);
    const u = h.unit ? ` ${h.unit}` : "";
    if (!f) {
      h.result = `<b class="good-text">Resolved</b>: the finding is gone (was ${h.metric}${u}).`;
      h.good = true;
    } else {
      const area = f.extra?.far_mm2 as number | undefined; // stitching: less badly tied ground counts too, if the farthest spot is no worse
      const less = h.area != null && area != null && area < h.area && f.metric_value <= (h.metric ?? 0) + 0.1;
      const better = less || (h.metric ?? 0) > f.metric_value + 1e-9;
      h.result = `${less ? `Ground far from a via: ${h.area} mm² → <b class="good-text">${area} mm²</b>. ` : ""}${esc(f.metric_name)}: ${h.metric}${u} → <b class="${better ? "good-text" : "warn-text"}">${f.metric_value}${u}</b>${better ? "" : " (not better yet: keep going and save again)"}`;
      h.good = better;
    }
  } else {
    h.result = "Saved in KiCad and re-analysed.";
    h.good = true;
  }
  renderHandoff();
}

async function showInKiCad(f: Finding) {
  if (kicadCannot()) return;
  toast("Asking KiCad…");
  try {
    const r = await api.kicadSelect(f.item_uuids);
    toast(
      r.selected
        ? `Selected ${plural(r.selected, "item")} in KiCad${r.zoomed ? " and zoomed to them" : ""}.${r.front?.text ? ` ${r.front.text}` : ""}`
        : "KiCad found none of these items. Is the open board the same, saved version?",
    );
  } catch (e) {
    toast(String((e as Error).message), "error");
  }
  refreshKiCad();
}

function renderFoot() {
  if (!analysis) return ($("foot").innerHTML = "");
  const errs = analysis.errors.map((e) => `<div class="err">Check failed: ${esc(e.check)}: ${esc(e.error)}</div>`).join("");
  $("foot").innerHTML = `${errs}
    <div>Ordered by likely effect. That does not predict a compliance test result.</div>`;
}

// ---- batch -------------------------------------------------------------------------------

/** "14 s of about 40 s". The estimate is rough: some boards take KiCad many times longer than others of their size. */
function howLong(p: CheckProgress): string {
  const t = (s: number) => (s < 100 ? `${Math.max(1, Math.round(s))}\u00a0s` : `${Math.floor(s / 60)}\u00a0min\u00a0${String(Math.round(s % 60)).padStart(2, "0")}\u00a0s`);
  if (!p.expected) return t(p.elapsed);
  return p.elapsed <= p.expected * 1.2 ? `${t(p.elapsed)} of about ${t(p.expected)}` : `${t(p.elapsed)}, longer than the usual ${t(p.expected)}; it may take several minutes`;
}

function checkLine(): string {
  const c = lastStatus.check;
  if (!c || c.state === "idle") return "";
  if (tooOld()) return `<span class="dot off"></span><span class="small muted">Fixes cannot be checked on this board</span>`;
  const p = c.progress;
  if (p && p.what !== "write") {
    const what = { fixes: c.message, moves: "Checking the queued moves together", order: `Checking the board as saved against ${analysis?.fab.fab ?? "the fab"}'s published rules` }[p.what];
    return `<span class="spinner tiny"></span><span class="small muted" title="${esc(p.now.length ? `KiCad is checking: ${p.now.join("; ")}` : "")}">${esc(what)} · ${howLong(p)}</span> <button class="linkbtn small" data-stop-check title="What is being checked then counts as not checked, never as passed">Stop</button>`;
  }
  const cls = { done: "good", running: "warn", unavailable: "off", error: "bad" }[c.state];
  const msg = c.stopped ? "You stopped the check, so the fixes are not checked" : c.state === "unavailable" ? "Fixes could not be checked; open one to see why" : c.message || c.state;
  return `<span class="dot ${cls}"></span><span class="small muted">${esc(msg)}</span>${c.state === "unavailable" || c.state === "error" ? ` <button class="linkbtn small" data-retry-check>Check again</button>` : ""}`;
}

function counts(c: { vias: number; tracks?: number; zones?: number }): string {
  const parts = [];
  if (c.vias) parts.push(plural(c.vias, "via"));
  if (c.tracks) parts.push(plural(c.tracks, "track"));
  if (c.zones) parts.push(plural(c.zones, "zone edit"));
  return parts.join(", ") || "nothing";
}

/** Under the list of problems: how the fixes are being checked, and that some wait to be written. */
function renderBatchBar() {
  const el = $("batchBar");
  if (!analysis) return void (el.hidden = true);
  if (inUse(el, renderBatchBar)) return;
  const b = analysis.batch, nm = moves.approved.length;
  const what = [b.items.length ? `${plural(b.items.length, "fix", "fixes")} (${counts(b)})` : "", nm ? plural(nm, "nudged trace") : ""].filter(Boolean).join(" and ");
  const c = lastStatus.check, checks = analysis.findings.some((f) => f.preview && f.decision !== "waived") || !!nm || c?.state === "running" || c?.state === "error" ? checkLine() : "";
  el.hidden = !what && !checks;
  setHtml(el, `${what ? `<button class="linkline" data-go="changes"><span>${what} ${b.items.every((i) => i.drc === "passed") && moves.approved.every((m) => m.drc === "passed") ? "ready to write" : "in the batch, not ready yet"}</span><span class="go">Changes ›</span></button>` : ""}<div class="bb-check">${checks}</div>`);
}

/** The board under the tab Changes: everything that would be written. */
function showWritten() {
  const boxes = [
    ...(analysis?.batch.items ?? []).map((i) => analysis!.findings.find((f) => f.id === i.finding_id)?.bbox),
    ...moves.approved.map((m) => moveBox(m.id)),
  ].filter(Boolean) as number[][];
  if (boxes.length) view.zoomTo([Math.min(...boxes.map((b) => b[0])), Math.min(...boxes.map((b) => b[1])), Math.max(...boxes.map((b) => b[2])), Math.max(...boxes.map((b) => b[3]))], 0.15);
}

/** The extent of a move's before and after copper. */
function moveBox(id: string): number[] | null {
  const m = moves.approved.find((x) => x.id === id);
  if (!m) return null;
  const pts = [...m.before, ...m.after].flat();
  if (!pts.length) return null;
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
}

function renderBatch() {
  const el = $("batchView");
  if (!analysis || inUse(el, renderBatch)) return;
  const b = analysis.batch;
  const job = writing();
  const wait = job ? "disabled" : "";
  const kicadOpen = !!lastStatus.kicad_has_it_open;
  const canReload = !!lastStatus.kicad_can_reload;
  const blocked = kicadOpen && !canReload;
  const name = analysis.board.name;
  const items = b.items
    .map(
      (i) => `<li data-id="${i.finding_id}"><div class="bi-t">${esc(i.title)}</div>
        <div class="small"><span class="muted">${counts(i)}${i.variant ? ` (${esc(i.variant.toLowerCase())})` : ""} ·</span> <b class="before">${fmtNum(i.before)}</b> → <b class="after">${fmtNum(i.after)} ${esc(i.unit)}</b>
        ${ruleTags(analysis!.findings.find((f) => f.id === i.finding_id)?.preview?.rules, analysis!.fab.fab ?? "")}
        <button class="linkbtn" data-remove="${i.finding_id}" ${wait}>remove</button></div></li>`,
    )
    .join("");
  const mv = moves.approved;
  // ready once there is something to write and every fix and move has passed the project's rules and the fab's
  const ready = !job && (b.items.length > 0 || mv.length > 0) && b.items.every((i) => i.drc === "passed") && mv.every((m) => m.drc === "passed");
  const moveItems = mv
    .map(
      (m) => `<li data-move="${m.id}"><div class="bi-t">${{ track: "Trace", via: "Via", zone: "Plane edge" }[m.kind]} move · ${esc(m.name ?? m.net)} <span class="muted">${esc(m.layer)}</span></div>
        <div class="small"><span class="muted">${esc(m.note)}</span> ${planeHtml(m.plane || [], false)}
        ${ruleTags(m.rules, analysis!.fab.fab ?? "")}
        <button class="linkbtn" data-unmove="${m.id}" ${wait}>undo</button></div>
        ${m.rules ? ruleNotes(m.rules, analysis!.fab.fab ?? "") : ""}</li>`,
    )
    .join("");
  const hist = [...b.history]
    .reverse()
    .map(
      (h) => `<li><div><b>${new Date(h.at * 1000).toLocaleString([], { dateStyle: "short", timeStyle: "short" })}</b>
        <span class="muted">· ${h.counts ? counts(h.counts) : plural(h.vias.length, "via")} to ${h.target === "board" ? "the board" : esc(h.written_to.split("/").pop()!)}</span>
        ${h.rolled_back ? ((h.rolled_back as { partial?: boolean }).partial ? '<span class="tag warn">partly rolled back</span>' : '<span class="tag">rolled back</span>') : h.unfinished ? '<span class="tag warn" title="The write was recorded but not confirmed. Rolling back takes out whatever of it is on the board.">not confirmed</span>' : ""}</div>
        <div class="small muted">${h.findings.map((f) => (h as { kind?: string }).kind === "moves" || f.before == null ? esc(f.title) : `${esc(f.title.split(" changes")[0])} ${fmtNum(f.before)} → ${fmtNum(f.after)} ${esc(f.unit)}`).join(" · ")}</div>
        ${h.held_back.length ? `<div class="small warn-text">Held back: ${h.held_back.map((x) => esc(x.title)).join(", ")} (${esc(h.held_back[0].reason)})</div>` : ""}
        ${h.target === "board" && !h.rolled_back ? `<button class="btn" data-rollback="${h.id}" ${wait}>Roll back</button>` : ""}
      </li>`,
    )
    .join("");
  const html = `
    <h3>Ready to write</h3>
    ${job ? `<div class="card wprogress" role="status"><span class="spinner tiny"></span> <b>${esc(job.what)}</b> <span id="wStep"></span>${lastStatus.check?.progress?.what === "write" ? ` <button class="linkbtn" data-stop-check title="Nothing is written then">Stop</button>` : ""}</div>` : ""}
    ${batchResult ? `<div class="card ${batchResult.ok ? "ok" : "bad"}" role="status">${esc(batchResult.text)}</div>` : ""}
    ${b.items.length || mv.length ? `<div class="bb-check">${checkLine()}</div>` : ""}
    ${!b.items.length && !mv.length ? "" : `<p class="muted small">${mv.length && !b.items.length ? "Your moves" : mv.length ? "Accepted fixes and your moves" : "Accepted fixes"}, applied together in one write. The whole batch is checked once more first, against this project's rules${analysis.fab.build ? ` and ${esc(analysis.fab.fab!)}'s published rules` : " (no fab is picked)"}; a fix that clashes is held back, and a move that does stops the write.</p>`}
    ${b.items.length ? `<h4>Fixes</h4><ol class="blist">${items}</ol>` : mv.length ? "" : `<p class="muted">Nothing. Fixes you accept (marked <span class="tag fixtag">fix ready</span>) and traces you nudge collect here and are written together.</p>`}
    ${mv.length ? `<h4>Moves</h4><ol class="blist">${moveItems}</ol>` : ""}
    ${b.items.length || mv.length ? `<p class="small muted">Every change is drawn on the board: new copper in green, removed copper hatched, a moved trace in its layer colour with a green edge (red-orange if it leaves a fast net more over a gap), its old place as a dashed ghost. Click an item to zoom to it.</p>` : ""}
    ${
      (b.items.length || mv.length) && analysis.warnings?.some((w) => w.code === "old_format")
        ? `<p class="small warn-text">This file is in an older KiCad format. KiCad 9 reads what the advisor adds to it, but KiCad 6 or 7 may no longer open the file. If you still use one of those, write to a copy.</p>`
        : ""
    }
    ${b.stale.length ? `<p class="small warn-text">${b.stale.length} accepted fix(es) no longer apply to the board as it is now and will be left out.</p>` : ""}
    ${
      b.items.length || mv.length
        ? `<div class="apply">
      <button class="btn primary" id="applyBoard" ${blocked || !ready ? "disabled" : ""}>Write to ${esc(name)}.kicad_pcb${canReload ? " and reload in KiCad" : ""}</button>
      <button class="btn ${blocked ? "primary" : ""}" id="applyCopy" ${ready ? "" : "disabled"}>Write to a copy (${esc(name)}-emc.kicad_pcb)</button>
      <p class="small muted">${
        canReload
          ? `KiCad has ${esc(name)} open: it saves first (if that changes the file, nothing is written and the board is re-analysed), the batch is written with a restore point in ${esc(name)}-emc-restore/, then KiCad reloads it. Press B in KiCad to refill zones.`
          : blocked
            ? `KiCad has ${esc(name)} open in a window the advisor cannot reach (another board is in front, or the KiCad API is off), so it cannot reload it after writing. Write to a copy, or switch KiCad to this board with the button at the top.`
            : `A restore point of the board is saved in ${esc(name)}-emc-restore/ first. After writing, open the board in KiCad and press B to refill zones.`
      }${ready || job ? "" : tooOld() ? " Nothing can be written, because nothing can be checked on this board." : mv.some((m) => m.drc === "failed") ? " Undo the moves that break a rule first." : mv.some((m) => m.drc === "unchecked") || b.items.some((i) => i.drc === "unavailable") ? " Something here could not be checked, so nothing can be written." : " Waiting for the checks to finish."}</p>
    </div>`
        : ""
    }
    ${canReload ? `<div class="row"><button class="btn" id="refillKicad" ${wait} title="KiCad refills every zone and saves; the advisor then re-reads the board">Refill zones in KiCad</button></div>` : ""}
    ${lastStatus.copy_exists ? `<div class="row"><button class="btn" id="openCopy" ${wait}>Open ${esc(name)}-emc.kicad_pcb in KiCad</button></div>` : ""}
`;
  const past = $("batchHist");
  if (!inUse(past, renderBatch) && setHtml(past, hist ? `<p class="muted small">Every write keeps a restore point.</p><ul class="bhist">${hist}</ul>` : `<p class="muted">No fixes or moves written yet. Every write keeps a restore point.</p>`))
    past.querySelectorAll<HTMLButtonElement>("[data-rollback]").forEach((x) => x.addEventListener("click", () => rollBack(x.dataset.rollback!)));
  const fresh = setHtml(el, html);
  showProgress();
  if (!fresh) return;
  el.querySelectorAll<HTMLButtonElement>("[data-remove]").forEach((x) =>
    x.addEventListener("click", async () => {
      await decideOn(x.dataset.remove!, "unaccept");
      renderBatch();
    }),
  );
  el.querySelectorAll<HTMLButtonElement>("[data-unmove]").forEach((x) =>
    x.addEventListener("click", (e) => {
      e.stopPropagation();
      moves.reject(x.dataset.unmove!);
    }),
  );
  el.querySelectorAll<HTMLElement>(".blist li").forEach((li) =>
    li.addEventListener("click", (e) => {
      if ((e.target as HTMLElement).closest("button")) return;
      const box = li.dataset.move ? moveBox(li.dataset.move) : analysis?.findings.find((f) => f.id === li.dataset.id)?.bbox;
      if (box) view.zoomTo(box, 0.6);
    }),
  );
  $("refillKicad")?.addEventListener("click", () =>
    write("Refilling zones in KiCad", async () => {
      const before = analysis;
      await adopt((await kicadRefill()).analysis as Analysis);
      return `KiCad refilled the zones and saved; the board was read again: ${changed(before, analysis)}.`;
    }),
  );
  $("applyBoard")?.addEventListener("click", () => applyBatch("board"));
  $("applyCopy")?.addEventListener("click", () => applyBatch("copy"));
  $("openCopy")?.addEventListener("click", async () => {
    try {
      const r = await api.openInKiCad();
      toast(`Opening ${r.opened.split("/").pop()} in KiCad's PCB editor.`);
    } catch (e) {
      toast((e as Error).message, "error");
    }
  });
}

function rollBack(id: string) {
  const shape = analysis?.batch.history.find((h) => h.id === id)?.findings.find((f) => f.title.startsWith("New outline for ")); // written from the tab Shapes, always alone
  if (!confirm(shape ? `Give the zone its old outline back? (${shape.title}.) Other changes made since are kept.` : "Undo this batch on the board (its vias, tracks, moves and zone edits)? Other changes made since are kept.")) return;
  void write(shape ? "Putting the old outline back" : "Rolling back the batch", async () => {
    const before = analysis;
    const r = (await api.rollback(id)) as Analysis & { rollback?: Record<string, unknown> };
    await adopt(r);
    const rb = r.rollback as { partial?: boolean; not_found?: number; zones_left?: string[]; segments_left?: string[] } | undefined;
    if (rb?.partial) {
      const parts = [
        rb.not_found ? `${plural(rb.not_found, "added item")} no longer on the board` : "",
        rb.segments_left?.length ? `${plural(rb.segments_left.length, "moved segment")} edited since, left as they are` : "",
        rb.zones_left?.length ? `${plural(rb.zones_left.length, "zone")} left as they are` : "",
      ].filter(Boolean);
      throw new Error(`Rolled back only partly: ${parts.join("; ")}. The restore point in the -emc-restore folder has the board from before.`);
    }
    return `${shape ? "The old outline is back" : "Batch rolled back"}: ${changed(before, analysis)}. Refill zones in KiCad (B).`;
  });
}

let myWrite: { what: string; since: number } | null = null; // a write this window asked for
let batchResult: { ok: boolean; text: string } | null = null; // how the last one ended; stays until the next

/** The write in progress, from this window or another. */
function writing(): { what: string; since: number } | null {
  return myWrite ?? lastStatus.writing ?? null;
}

/** The step a write is at and how long it has run, without rebuilding anything around it. */
function showProgress() {
  const job = writing();
  const el = $("wStep");
  const p = lastStatus.check?.progress;
  if (job && el) el.textContent = `${lastStatus.writing?.step ? `· ${lastStatus.writing.step} ` : ""}· ${p?.what === "write" ? howLong(p) : `${Math.max(0, Math.round(Date.now() / 1000 - job.since))} s`}`;
}

/** Run a write: progress and locked controls until the server is done and the page shows the result. */
async function write(what: string, run: () => Promise<string>) {
  if (writing()) return;
  myWrite = { what, since: Date.now() / 1000 };
  batchResult = null;
  renderBatch();
  renderSync();
  const tick = setInterval(showProgress, 500);
  try {
    const text = await run();
    if (text) batchResult = { ok: true, text }; // "": nothing was written, and who asked says why
  } catch (e) {
    batchResult = { ok: false, text: (e as Error).message };
  }
  await moves.load();
  await pollOnce().catch(() => {});
  clearInterval(tick);
  myWrite = null;
  if (batchResult && nav.tab !== "changes") toast(batchResult.text, batchResult.ok ? "info" : "error");
  renderAll();
}

async function applyBatch(target: "board" | "copy") {
  const copy = `${analysis?.board.name}-emc.kicad_pcb`;
  const replace = target === "copy" && !!lastStatus.copy_exists;
  if (replace && !(await ask(`<b>Replace ${esc(copy)}?</b><p class="muted">It is already there. Anything you changed in it is lost; the project and rules files beside it are replaced too.</p>`, "Replace it"))) return;
  return write(target === "copy" ? "Writing the batch to a copy" : "Writing the batch", async () => {
    const before = analysis;
    const { record: rec, analysis: a } = await api.applyBatch(target, replace);
    await adopt(a);
    const what = [rec.counts ? counts(rec.counts) : plural(rec.vias.length, "via"), rec.held_back.length ? `held back ${rec.held_back.length} that clashed` : ""].filter(Boolean).join("; ");
    const where = rec.written_to.split("/").pop();
    if (target === "copy") return `Wrote ${what} to ${where}. The board itself is unchanged and the batch is still here, ready to be written to it.`;
    const restore = rec.restore_point?.split("/").slice(-2).join("/");
    return `Wrote ${what} to ${where}: ${changed(before, analysis)}. Restore point: ${restore}. Refill zones in KiCad (B).`;
  });
}

let lostMoves: DroppedMove[] = []; // queued on a server run that has ended

/** Queued moves that a save made impossible: listed by name until you have read them. */
function renderDropped() {
  const el = $("droppedBox");
  const gone = [...moves.dropped, ...lostMoves];
  el.hidden = !gone.length;
  const fresh = setHtml(el, gone.length
    ? `<b>${plural(gone.length, "queued move")} dropped</b>
       <ul>${gone.map((d) => `<li><b>${esc(d.name)}</b> on ${esc(d.layer)} <span class="muted">(${esc(d.note.split(";")[0])})</span>: ${esc(d.reason)}</li>`).join("")}</ul>
       <button class="btn" data-seen>Read, take it off</button>`
    : "");
  if (fresh)
    el.querySelector("[data-seen]")?.addEventListener("click", async () => {
      await moveApi.droppedSeen().catch(() => {}); // e.g. the server was restarted: there is nothing left to forget
      moves.dropped = lostMoves = [];
      renderDropped();
      renderCaps();
      void moves.load();
    });
}

// ---- sync with the file on disk ------------------------------------------------------------

/** What is known about the file. "ok" only while the server confirms it; nothing else turns it green. */
let sync: Sync = "unknown";
let syncWhy = "";

function setSync(s: Sync, why = "") {
  sync = s;
  syncWhy = why;
  renderSync();
}

const renderSync = () => renderKline();

const clock = (t: number) => {
  const d = new Date(t * 1000), time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return d.toDateString() === new Date().toDateString() ? time : `${d.toLocaleDateString([], { day: "numeric", month: "short" })}, ${time}`;
};
let kicad: { state: "on" | "empty" | "other" | "off" | "ask"; other: string; say: string } = { state: "ask", other: "", say: "" };
let waitingTitle = "";

/** The line that is always there: what was last seen in KiCad, and what the page waits for. */
function renderKline() {
  const el = $("kline");
  el.hidden = !analysis && sync !== "offline";
  $("followBox").hidden = !analysis;
  if (el.hidden) return;
  const a = analysis, job = writing();
  const seen = seenLine({ sync, why: syncWhy, at: a ? clock(a.board.fingerprint.mtime) : "", writing: job?.what ?? "", kicad: kicad.state, other: kicad.other, follow: autoReanalyse });
  const dot = seen.dot === "busy" ? `<span class="spinner tiny"></span>` : `<span class="dot ${{ good: "good", need: "warn", bad: "bad", idle: "off" }[seen.dot]}"></span>`;
  setHtml($("kSeen"), `${dot}<b>${esc(seen.head)}</b>${seen.rest ? `<span class="krest">${esc(seen.rest)}</span>` : ""}`);
  const go = $("kicadGo");
  go.hidden = !seen.act || !seen.label;
  if (go.textContent !== seen.label) go.textContent = seen.label;
  go.dataset.k = seen.act;
  go.title = seen.act === "kicad" ? kicad.say : "";
  const c = stitch.waits, drops = moves.dropped.length + lostMoves.length;
  const w = waitLine({ ...c, job: c.job, dropped: drops, reroute: handoff && !handoff.good ? handoff.label : "", seen: c.seen || (a?.changes?.compared && a.changes.kind === "last" ? (a.changes.summary ?? "") : "") });
  const on = $("kWait");
  if (!inUse(on, renderKline))
    setHtml(on, `${w.kind === "busy" ? `<span class="spinner tiny"></span>` : ""}<span${w.kind ? "" : ` title="${esc(w.text)}"`}>${esc(w.text)}${w.bold ? ` <b>${esc(w.bold)}</b>` : ""}</span>${
      w.act === "copy" ? `<button class="btn" data-caps="copy" data-v="${stitch.copiedAt}">Copy again</button>` : ""}${w.act && nav.tab !== "changes" && !stitch.onPage ? `<button class="btn" data-go="changes">Show</button>` : ""}`);
  on.className = `kwait ${w.kind === "busy" ? "working" : w.kind}`;
  waitingTitle = w.title;
  changes.title();
  renderMore();
}

/** What the line means, and whether saves are read without being asked. */
function renderMore() {
  const el = $("kMorePop"), a = analysis;
  if (el.hidden || !a || inUse(el, renderMore)) return;
  const t = a.timings;
  setHtml(el, `<p>The page shows the saved file. Edits that are not saved in KiCad are not seen until you save.</p>
    <p class="muted">${esc(kicad.say)}</p>
    ${syncWhy ? `<p>${esc(syncWhy)}</p>` : ""}
    <label class="field"><input type="checkbox" id="autoBox" ${autoReanalyse ? "checked" : ""}/> Read every new save by itself</label>
    <div class="row"><button class="btn" id="reBtn">Read the file again now</button></div>
    <p class="muted small">${esc(a.board.path)}<br>The last check took ${t.total_s.toFixed(1)} s (reading ${t.load_s.toFixed(1)} s).</p>`);
}
$("kMore").addEventListener("click", () => {
  const el = $("kMorePop");
  el.hidden = !el.hidden;
  $("kMore").setAttribute("aria-expanded", String(!el.hidden));
  renderMore();
});
$("kMorePop").addEventListener("click", (e) => (e.target as HTMLElement).closest("#reBtn") && void reanalyse());
$("kMorePop").addEventListener("change", (e) => {
  autoReanalyse = (e.target as HTMLInputElement).checked;
  localStorage.setItem("emc.auto", autoReanalyse ? "1" : "0");
  renderKline();
  pollSoon();
});
function closePops(e?: Event) {
  const t = e?.target as HTMLElement | undefined;
  if (!t?.closest(".kicad-wrap")) $("kicadPop").hidden = true;
  if (!t?.closest(".kmore-wrap") && !$("kMorePop").hidden) ($("kMorePop").hidden = true), $("kMore").setAttribute("aria-expanded", "false");
}

async function reanalyse() {
  if (reanalysing) return;
  reanalysing = true;
  setSync("busy");
  const queued = moves.approved.length;
  try {
    await adopt(await api.reanalyse());
    await moves.load();
    const kept = moves.approved.length;
    if (queued && kept) toast(`${plural(kept, "queued move")} kept; KiCad DRC is checking ${kept === 1 ? "it" : "them"} again.`);
    handoffResult();
    setSync("ok");
  } catch (e) {
    // onLost and onSwitched have set their own state already
    if (sync === "busy") setSync("unreadable", (e as Error).message);
  } finally {
    reanalysing = false;
    renderAll();
    setupFlow.refresh();
  }
}

// ---- Claude shows something ----------------------------------------------------------------

const cowork = new Cowork(
  {
    view,
    findings: () => analysis?.findings ?? [],
    hasLoop: async (id) => {
      await loopScreen.refresh();
      return loopScreen.has(id);
    },
    copper: () => analysis?.board.copper_layers ?? [],
    ready: () => !!analysis && !loading && $("switched").hidden,
    open: () =>
      document.querySelector("dialog[open], .blocking:not([hidden])") || !$("kicadPop").hidden || !$("kMorePop").hidden
        ? "a dialog is open"
        : setupFlow.active
          ? "the setup is open"
          : nav.tab === "changes"
            ? "the tab Changes is open"
            : moves.tool !== "view"
              ? "a move is open"
              : waiving
                ? "a waiver is being written"
                : answering
                  ? "an answer is being worked out"
                  : stitch.lively
                    ? "capacitors are being worked on"
                    : gerbers.working
                      ? "the Gerbers are being made"
                      : "",
    loopOpen: () => (loopScreen.active ? (loopScreen.at ?? "") : null),
    clear: () => {
      closePops();
      if (setupFlow.active) setupFlow.close();
      if (moves.tool !== "view") moves.setTool("view");
      if (loopScreen.active) goTab("problems");
    },
    select: (id) => id && select(id), // a net, a part or a place moves only the picture
    shape: onBoard,
    preview: (before) => {
      const f = current();
      if (!f?.preview) return false;
      showBefore = before;
      updateGhosts();
      renderFindings();
      return true;
    },
    loop: (id) => showLoops(true, id),
    hasTab: (id) => TABS.some(([t]) => t === id),
    tab: (id) => (goTab(id as Tab, { from: here() ?? nav.from }), TABS.find(([t]) => t === id)?.[1] ?? ""),
    layersChanged: () => {
      renderLayerBar();
      renderPointer(lastStatus);
    },
    remember: () => {
      const was = { tab: nav.tab, from: nav.from, selected, member, gone, showBefore, openNoteType, loop: loopScreen.at ?? undefined, step: setupFlow.active ? setupFlow.step : undefined, top: $(`v-${nav.tab}`).scrollTop };
      return () => {
        const at = analysis && was.selected ? rowOf(analysis, was.selected) : null; // it may be gone since
        ({ showBefore, openNoteType } = was);
        waiving = null;
        selected = at?.id ?? null;
        gone = at ? null : was.gone;
        member = at ? was.member : null;
        goTab(was.tab, { from: was.from, loop: was.tab === "loops" ? was.loop : undefined, step: was.step });
        if (was.tab !== "loops") view.setFinding(onBoard());
        renderFindings();
        updateGhosts();
        changes.render();
        $(`v-${was.tab}`).scrollTop = was.top;
      };
    },
  },
  $("claudeLine"),
  [$<HTMLInputElement>("followTop"), $<HTMLInputElement>("followLine")],
);

/** Ask the server where things stand, and catch up. */
let pointer: Pointer | null = null;
const pointersClosed = new Set<string>(); // session and number of those you dismissed

/** Guide lines that a save took along into the board file: said until they are gone. Only your click removes them. */
let clearing = false;
function renderGuides(s: Status) {
  const g = s.guides, el = $("guidesLine"), b = el.querySelector("button")!;
  el.hidden = !g || !!handoff?.r.guide_lines; // the reroute's own box has the button for them
  if (!g) return;
  if (el.firstElementChild!.textContent !== g.text) el.firstElementChild!.textContent = g.text;
  if (b.textContent !== g.label) b.textContent = g.label;
  b.disabled = clearing || !!writing();
}
$("guidesLine").querySelector("button")!.addEventListener("click", async () => {
  clearing = true;
  renderGuides(lastStatus);
  try {
    const r = await api.kicadClearGuides(true);
    toast(`Removed ${plural(r.removed, "guide line")} from the board${r.saved ? " and saved it" : ""}.`);
  } catch (e) {
    toast((e as Error).message, "error");
  }
  clearing = false;
  pollSoon();
});

/** One line over the board. It moves nothing by itself: only Show does. */
function renderPointer(s: Status) {
  const p = s.pointer ?? null, el = $("agentLine");
  pointer = p && !pointersClosed.has(`${s.session} ${p.n}`) ? p : null;
  if (pointer) {
    const [label, note] = [el.querySelector("b")!, el.querySelector(".say > span")!];
    const a = `Agent points at ${pointer.label}`, b = pointer.note ? `: ${pointer.note}` : "";
    if (label.textContent !== a) label.textContent = a;
    if (note.textContent !== b) note.textContent = b;
  }
  el.hidden = !pointer || cowork.showing; // one line at a time
}

$("agentLine").addEventListener("click", (e) => {
  const act = (e.target as HTMLElement).closest<HTMLElement>("[data-a]")?.dataset.a, p = pointer;
  if (!act || !p) return;
  if (act === "close") {
    pointersClosed.add(`${lastStatus.session} ${p.n}`);
    return renderPointer(lastStatus);
  }
  const id = p.id.slice(2), lost = () => toast(`${p.label} is not on the board as it is now`);
  if (p.id.startsWith("l:")) return loopScreen.has(id) ? showLoops(true, id) : lost();
  if (loopScreen.active) goTab("problems");
  if (p.id.startsWith("f:")) return analysis?.findings.some((f) => f.id === id) ? select(id, true) : lost();
  if (p.bbox?.length === 4 && p.bbox.every(Number.isFinite)) view.zoomTo(p.bbox);
  else lost();
});

async function pollOnce() {
  const s = await api.status().catch((e) => {
    setSync("offline"); // also an answer that makes no sense, or none in time
    throw e;
  });
  const seen = (x: Status) => JSON.stringify([x.check, x.check?.state === "running" && Date.now(), x.kicad_has_it_open, x.kicad_can_reload, x.copy_exists, !!x.writing, x.reranking]);
  const before = lastStatus;
  lastStatus = s;
  if (loading) return;
  if (!analysis) {
    if (s.open) await loadCurrent();
    else if (s.refused) $("emptyWhy").textContent = `${s.refused.path.split("/").pop()} was not opened. ${s.refused.reason}`;
    return;
  }
  if (s.path !== conn.board) {
    setSync("other");
    return showSwitched(s);
  }
  if (!$("switched").hidden) showSwitched(null);
  renderPointer(s);
  renderGuides(s);
  if (s.session !== analysis.session && moves.approved.length) {
    // the server was restarted: it knows nothing of the moves shown here
    const lost = moves.approved.map((m) => ({ id: m.id, kind: m.kind, layer: m.layer, name: m.name ?? m.net, note: m.note, reason: "the advisor server was restarted" }));
    await moves.load();
    lostMoves = [...lostMoves, ...lost.filter((d) => !moves.approved.some((m) => m.id === d.id))];
    renderDropped();
  }
  if (s.writing) renderSync();
  else if (s.stale && s.caps?.job && (!s.caps.job.can_stop || s.caps.job.saved)) setSync("busy"); // the job goes on with this save, or has just written the board: the server reads it by itself
  else if (s.unreadable) setSync("unreadable", s.unreadable);
  else if (s.stale && autoReanalyse) {
    stitch.follow(s, `${analysis.version} ${analysis.analysed_at}`); // how a job ended is told at once, not after the analysis
    await reanalyse();
  }
  else if (s.stale) setSync("stale", s.reason);
  else {
    if (s.session !== analysis.session || s.version !== analysis.version || s.sha1 !== view.rev) {
      // a DRC result, or something done in another window
      const saved = s.sha1 !== view.rev;
      await adopt(await api.analysis());
      if (saved) handoffResult();
      renderAll();
      setupFlow.refresh();
    }
    setSync("ok");
  }
  if (s.moves_version !== moves.version) await moves.load();
  stitch.follow(s, `${analysis.version} ${analysis.analysed_at}`);
  renderCaps();
  if (JSON.stringify(before.caps?.job?.what) !== JSON.stringify(s.caps?.job?.what)) renderFindings();
  stitch.tick();
  if (seen(before) !== seen(s)) {
    renderBatchBar();
    renderBatch();
    loopScreen.render();
  }
}

/** Something was just changed on the server: look now instead of at the next turn. */
let soon = false; // also if a turn is under way: its answer may be from before the change
function pollSoon() {
  soon = true;
  clearTimeout(pollTimer);
  pollTimer = window.setTimeout(poll, 50);
}

async function poll() {
  soon = false;
  if (!reanalysing && !loading) {
    try {
      await pollOnce();
    } catch {
      if (sync === "ok") setSync("unknown"); // the pill already says it if the server is away
    }
  }
  clearTimeout(pollTimer);
  pollTimer = window.setTimeout(poll, soon ? 50 : writing() || stitch.lively || lastStatus.reranking === "running" ? 1000 : 2000);
}
let pollTimer = 0;

conn.onLost = () => setSync("offline");
conn.onSwitched = () => {
  setSync("other");
  clearTimeout(pollTimer);
  pollTimer = window.setTimeout(poll, 50);
};

async function kicadSwitch(beside = false) {
  const pop = $("kicadPop");
  if (!analysis) return;
  toast("Asking KiCad…");
  try {
    const r = await api.kicadSwitch(beside);
    if (r.needs === "choice") {
      $("toast").hidden = true;
      const [other, own] = r.open_path ? apart(r.open_path, analysis.board.path) : [r.open_board!, analysis.board.name];
      pop.innerHTML = `<div class="small"><b>KiCad has ${esc(other)} open.</b> Switching KiCad to ${esc(own)} closes it; KiCad asks first if anything is unsaved.</div>
        <div class="row">
          <button class="btn primary" data-k="switch">Switch KiCad to ${esc(analysis.board.name)}</button>
          <button class="btn" data-k="beside">Open in a separate window</button>
          <button class="btn" data-k="cancel">Cancel</button>
        </div>`;
      pop.hidden = false;
      pop.querySelectorAll<HTMLButtonElement>("[data-k]").forEach((b) =>
        b.addEventListener("click", async () => {
          pop.hidden = true;
          if (b.dataset.k === "beside") return kicadSwitch(true);
          if (b.dataset.k !== "switch") return;
          try {
            toast((await api.kicadSwitchConfirm()).done);
            setTimeout(refreshKiCad, 4000);
          } catch (e) {
            toast(String(e), "error");
          }
        }),
      );
      return;
    }
    pop.hidden = true;
    toast(r.done ?? "done");
    setTimeout(refreshKiCad, 4000);
  } catch (e) {
    toast(String(e), "error");
  }
}

let kicadMissed = 0;
async function refreshKiCad() {
  try {
    const k = await api.kicadStatus();
    // busy with a tool or a dialog, or one late answer: that says nothing about the board, so what was seen last stays
    kicadMissed = k.connected ? 0 : kicadMissed + 1;
    if (kicad.state === "on" && ((k.busy && !k.open_board) || kicadMissed === 1)) return;
    const own = analysis ? `${analysis.board.name}.kicad_pcb` : "the board";
    const [other, name] = analysis && k.open_path ? apart(k.open_path, analysis.board.path) : [k.open_board ?? "", own];
    setKicadOff(
      !k.connected
        ? "KiCad is not connected: open this board in KiCad (button in the line at the top) to reroute it or show items there."
        : !k.open_board
          ? "KiCad has no board open: open this one (button in the line at the top) to reroute it or show items there."
          : analysis && k.same_board === false
            ? `KiCad shows ${other}, not this board. Switch it first, with the button in the line at the top.`
            : "",
    );
    kicad = !k.connected ? { state: "off", other: "", say: `KiCad does not answer the advisor. ${k.message ?? ""} The button opens ${own} in KiCad.` }
      : !k.open_board ? { state: "empty", other: "", say: `KiCad is running without a board. The button opens ${own} there.` }
        : analysis && k.same_board === false ? { state: "other", other, say: `KiCad shows ${other}, not ${name}. The button switches it.` }
          : { state: "on", other: "", say: `KiCad ${k.version ?? ""} has ${k.open_board} open. The button brings it to the front.` };
  } catch {
    kicad = { state: "ask", other: "", say: "It is not known what KiCad shows." };
    setKicadOff("It is not known whether KiCad has this board open: the advisor server does not answer.");
  }
  renderKline();
}

function setKicadOff(why: string) {
  if (why === kicadOff) return;
  kicadOff = why;
  renderFindings();
}

// ---- open dialog ---------------------------------------------------------------------

async function openPath(path: string, tab?: Tab) {
  if (loading) return;
  loading = true;
  busy(true, "Reading and analysing the board…");
  try {
    await showBoard(await api.open(path));
    if (tab) goTab(tab);
  } catch (e) {
    void showOpenDialog(path, `Could not open it: ${(e as Error).message}`);
  } finally {
    loading = false;
    busy(false);
  }
}

async function showOpenDialog(path = "", error = "") {
  const dlg = $<HTMLDialogElement>("openDlg");
  const input = $<HTMLInputElement>("pathInput");
  $("openError").textContent = error;
  input.value = path || (analysis?.board.path ?? localStorage.getItem("emc.lastBoard") ?? "");
  $("projList").innerHTML = `<li class="muted">Looking for KiCad projects…</li>`;
  dlg.returnValue = ""; // kept from the last time otherwise: Escape would open that path again
  dlg.showModal();
  input.focus();
  try {
    const p = await api.projects();
    $("projRoot").textContent = `Projects under ${p.root}`;
    $("projList").innerHTML = p.projects
      .map(
        (x) =>
          `<li><button type="button" data-path="${esc(x.path)}"><b>${esc(x.name)}</b><span class="muted small">${esc(
            x.path.replace(p.root + "/", ""),
          )}</span><span class="muted small">${new Date(x.mtime * 1000).toLocaleDateString()}</span></button></li>`,
      )
      .join("");
    $("projList")
      .querySelectorAll<HTMLButtonElement>("button")
      .forEach((b) =>
        b.addEventListener("click", () => {
          dlg.close();
          openPath(b.dataset.path!);
        }),
      );
  } catch (e) {
    $("projList").innerHTML = `<li class="muted">${esc((e as Error).message)}</li>`;
  }
}

$<HTMLDialogElement>("openDlg").addEventListener("close", () => {
  const dlg = $<HTMLDialogElement>("openDlg");
  if (dlg.returnValue === "go") {
    const v = $<HTMLInputElement>("pathInput").value.trim();
    if (v) openPath(v);
  }
});

// ---- glue ------------------------------------------------------------------------------

function renderAll() {
  $("empty").hidden = !!analysis;
  document.body.classList.toggle("noboard", !analysis);
  const bn = $("boardName");
  bn.textContent = analysis?.board.name ?? "Open a board";
  $("openBtn").title = analysis ? `${analysis.board.path}: click to open another board` : "Open a board";
  $("boardFacts").textContent = analysis ? `${plural(analysis.board.copper_layers.length, "layer")}, ${analysis.board.thickness} mm` : "";
  if (analysis) void review.refresh();
  void loopScreen.refresh(); // before the plane pieces: the server works on one of them at a time
  pieces.sync();
  pieces.refresh();
  renderLayerBar();
  if (moves.tool === "move" && tooOld()) moves.setTool("view");
  moves.render(); // its Move button is off on a board nothing can be checked on
  renderSetup();
  changes.render();
  ordering.render();
  renderCaps();
  renderQuestions();
  renderFindings();
  renderFoot();
  renderSync();
  renderDropped();
  renderBatch();
  gerbers.render();
  renderProbNotes();
  renderTabs();
  loopScreen.render();
  void shapes.sync();
}

$("openBtn").addEventListener("click", () => showOpenDialog());
$("findings").addEventListener("click", () => changes.movedOn());
$("keysBtn").addEventListener("click", showKeys);
$("emptyOpen").addEventListener("click", () => showOpenDialog());
view.onLight = (on) => {
  $("netKey").hidden = !on;
  view.canvas.parentElement!.classList.toggle("lit", on);
};
view.onCursor = (x, y) => ($("cursor").textContent = `${x.toFixed(2)}, ${y.toFixed(2)} mm`);

window.addEventListener("keydown", (e) => {
  if (shortcutsOff(e)) return;
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.key === "Escape" && (!$("kMorePop").hidden || !$("kicadPop").hidden)) return closePops();
  if (e.key === "?") return showKeys();
  if (!analysis || setupFlow.active || loopScreen.active) return;
  if (nav.tab !== "problems") {
    if (nav.tab === "review" && ["ArrowDown", "j", "ArrowUp", "k", "Escape"].includes(e.key)) {
      e.preventDefault();
      if (e.key === "Escape") review.select(null);
      else review.step(e.key === "ArrowDown" || e.key === "j" ? 1 : -1);
    } else if (e.key === "Escape") goBack();
    else if (e.key === "l") e.preventDefault(), showLoops(true);
    else if (e.key === "f") view.fit();
    else if (e.key === "g" && !e.repeat) pieces.toggle();
    return;
  }
  const list = visibleFindings();
  const cur = current();
  if (cur && ["a", "x", "w", "b", "v", "r", "t", "s"].includes(e.key)) {
    e.preventDefault();
    if (e.repeat) return;
    const row = analysis.findings.find((f) => f.id === selected)!;
    if (e.key === "a" && !member && partsOf(analysis, row).length) decideParts(row, wanted(partsOf(analysis, row)).some((p) => p.decision !== "accepted") ? "accept" : "unaccept");
    else if (e.key === "a" && cur.preview && (cur.decision === "accepted" || (cur.preview.drc === "passed" && slidAt(cur) === cur.preview.density?.mm)))
      decideOn(cur.id, cur.decision === "accepted" ? "unaccept" : "accept");
    else if (e.key === "x") void setAside(row, "skip");
    else if ((e.key === "r" || e.key === "t") && view.trackLayers(cur.item_uuids).length) rerouteInKiCad({ finding: cur, ripUp: e.key === "t", byKey: true });
    else if (e.key === "s" && cur.item_uuids.length) showInKiCad(member ? cur : onBoard()!);
    else if (e.key === "w") {
      openWaiver(selected!);
    } else if (e.key === "v" && cur.preview?.variants.length) {
      chooseVariant(cur, cur.preview.chosen + (e.shiftKey ? -1 : 1));
    } else if (e.key === "b" && cur.preview) {
      showBefore = !showBefore;
      updateGhosts();
      renderFindings();
    }
    return;
  }
  const at = gone?.at ?? -1, next = (by: 1 | -1) => {
    const id = neighbour(list.map((f) => f.id), selected, by, at) ?? selected ?? list[0]?.id;
    if (id) select(id, true);
  };
  if (e.key === "ArrowDown" || e.key === "j") {
    e.preventDefault();
    next(1);
  } else if (e.key === "ArrowUp" || e.key === "k") {
    e.preventDefault();
    next(-1);
  } else if (e.key === "Escape") {
    select(null);
  } else if (e.key === "l") {
    e.preventDefault();
    showLoops(true, cur?.check === "hot_loop" ? (cur.extra?.loop_id as string) : undefined);
  } else if (e.key === "f") {
    view.fit();
  } else if (e.key === "c" && !e.repeat) {
    toggleNetColours();
  } else if (e.key === "g" && !e.repeat) {
    pieces.toggle();
  }
});

$("kicadGo").addEventListener("click", () => ($("kicadGo").dataset.k === "reanalyse" ? void reanalyse() : void kicadSwitch()));
document.addEventListener("click", closePops);
// back from KiCad: do not show what was known before you left
window.addEventListener("focus", () => {
  clearTimeout(pollTimer);
  pollTimer = window.setTimeout(poll, 0);
  stitch.compare(true);
  void refreshKiCad();
});
const KEYS: [string, [string, string][]][] = [
  ["Review", [["↓ or j", "next finding"], ["↑ or k", "previous finding"], ["Esc", "close it"]]],
  ["Rule checks", [["↓ or j", "next problem"], ["↑ or k", "previous problem"], ["Esc", "back to the list"], ["a", "accept the fix, or take it back"], ["b", "before and after"], ["v", "another width of the cut"], ["x", "skip for now"], ["w", "waive with a reason"]]],
  ["In KiCad", [["s", "show in KiCad"], ["r", "reroute in KiCad"], ["t", "take up and reroute"]]],
  ["Picture", [["f", "whole board"], ["c", "colour by net, on white"], ["g", "colour the pieces of a plane"], ["m", "nudge a trace: drag, or arrow keys; Shift for larger steps"], ["p", "while nudging: push nearby traces aside"], ["u or Cmd/Ctrl+Z", "undo the last nudge"]]],
  ["Shapes", [["← ↑ → ↓", "move the control point you picked; Shift for larger steps"], ["Esc", "let go of it"]]],
  ["Tabs", [["l", "Hot loops, which lists its own keys"], ["← →", "on the row of tabs: the next one"], ["Esc", "back to the problem"], ["?", "this list"]]],
];
function showKeys() {
  const dlg = $<HTMLDialogElement>("keysDialog");
  dlg.innerHTML = `<div class="pd-head"><b>Keyboard</b></div><div class="pd-body keys">${KEYS.map(([t, ks]) => `<h4>${t}</h4>${ks.map(([k, what]) => `<div><kbd>${k}</kbd><span>${what}</span></div>`).join("")}`).join("")}</div><form method="dialog" class="pd-foot"><button class="btn">Close</button></form>`;
  if (!dlg.open) dlg.showModal();
}

// ---- a narrow window: the picture on top ------------------------------------------------------
{
  const pic = document.querySelector<HTMLElement>(".viewport")!, size = $("picSize"), off = $("picOff"), lay = $("picLayers");
  const say = () => {
    size.textContent = pic.classList.contains("larger") ? "Smaller picture" : "Larger picture";
    off.textContent = pic.classList.contains("off") ? "Show picture" : "Hide picture";
    lay.setAttribute("aria-expanded", String(pic.classList.contains("layers")));
  };
  size.addEventListener("click", () => (pic.classList.remove("off"), pic.classList.toggle("larger"), say()));
  off.addEventListener("click", () => (pic.classList.remove("larger", "layers"), pic.classList.toggle("off"), say()));
  lay.addEventListener("click", () => (pic.classList.remove("off"), pic.classList.toggle("layers"), say()));
  $("picFit").addEventListener("click", () => view.fit());
}

renderAll();
poll();
void refreshKiCad();
setInterval(refreshKiCad, 10000);
