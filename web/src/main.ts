import { CapsBlock } from "./caps";
import { Cowork } from "./cowork";
import "./style.css";
import { api, conn, kicadRefill, moveApi, partsApi, type DroppedMove, type Handoff, type PartsChoice } from "./api";
import { inUse, setHtml, shortcutsOff } from "./live";
import { Changes } from "./changes";
import { fabLine, openFab, Ordering, ruleNotes, ruleTags } from "./fab";
import { BoardView, layerColor } from "./render";
import { inMain, mainList, memberName, membersOf, noteTypes, rowOf, together, typeOf, undecided } from "./lists";
import { LoopScreen } from "./loops";
import { Moves, planeHtml } from "./moves";
import { Pieces } from "./pieces";
import { QuestionBlock } from "./questions";
import { ROLE_LABEL, SetupFlow, type Step } from "./setup";
import type { Analysis, BoardGeom, CheckProgress, Finding, Pointer, SetupPatch, Status } from "./types";

const $ = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T;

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
      renderBatch();
      renderFindings();
      renderDropped();
    },
    openBatch: () => showBatch(true),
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
        // the board jumps there and the panel stays, so the next row is still at hand; a second click goes to the text
        scrolledTo = selected === id ? null : id;
        return select(id, true);
      }
      select(null);
      if (bbox) view.zoomTo(bbox);
    },
    selected: () => selected,
    adopt: async (a) => {
      await adopt(a);
      renderAll();
    },
  },
  document.getElementById("changes")!,
);
const ordering = new Ordering(
  {
    analysis: () => analysis,
    pick: () => pickFab(),
    retry: () => void retryCheck(),
    show: ([x, y], label) => {
      select(null);
      const spot = { type: "circle", layer: null, coords: [x, y], style: "problem", width: 0.6, text: label };
      view.setFinding({ nets: [], shapes: [spot], bbox: [x - 2.5, y - 2.5, x + 2.5, y + 2.5] } as unknown as Finding, true);
      toast(label);
    },
  },
  document.getElementById("ordering")!,
);

const loopScreen = new LoopScreen(
  {
    view,
    analysis: () => analysis,
    esc: (x) => esc(x),
    toast: (m, k) => toast(m, k),
    leave: (to) => {
      showLoops(false);
      if (to?.stackup) openSetup("stackup");
      else if (to?.finding) select(to.finding, true);
    },
    onChange: () => renderLoopStrip(),
    answered: () => pollSoon(),
    reranking: () => lastStatus.reranking ?? "",
  },
  $("loopView"),
);

/** The hot-loop screen takes the panel and the board; the findings come back as they were. */
function showLoops(on: boolean, id?: string, move?: { ref: string; dx: number; dy: number; turn: number }) {
  if (!analysis || on === loopScreen.active) return;
  $("movesPanel").hidden = on;
  for (const x of PANEL_PARTS) $(x).hidden = on;
  (document.querySelector(".findings-head") as HTMLElement).hidden = on;
  if (on) {
    if (moves.tool !== "view") moves.setTool("view");
    $("movesPanel").hidden = true;
    if (pieces.on) pieces.toggle();
    view.setFinding(null);
    view.setGhosts([]);
    loopScreen.open(id, move);
    document.querySelector(".panel")!.scrollTop = 0;
  } else {
    loopScreen.close();
    moves.render();
    view.setFinding(onBoard(), true);
    renderAll();
    if (!selected) view.fit();
  }
}
const PANEL_PARTS = ["setup", "loopStrip", "changes", "ordering", "capsBox", "questions", "findings", "foot", "dismissed", "batchBar"];

function renderLoopStrip() {
  setHtml($("loopStrip"), analysis ? loopScreen.strip() : "");
}
$("loopStrip").addEventListener("click", (e) => (e.target as HTMLElement).closest("[data-loops]") && showLoops(true));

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
let member: string | null = null; // of the open group: this one alone; null: all of them
let openNoteType: string | null = null; // the type of note whose cards are listed
let autoReanalyse = localStorage.getItem("emc.auto") !== "0";
let reanalysing = false;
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
  const group = analysis?.findings.find((x) => x.id === selected)?.group?.id;
  analysis = a;
  if (geom && geom.sha1 !== view.rev) {
    view.setBoard(geom, !first);
    moves.forgetHit();
  }
  if (selected) {
    // the same fault may be led by another of its findings now
    const f = a.findings.find((x) => !x.merged_into && !!group && x.group?.id === group) ?? rowOf(a, selected);
    selected = f?.id ?? null;
    if (member && !(f && membersOf(a, f).some((x) => x.id === member))) member = null;
    if (!loopScreen.active) view.setFinding(onBoard()); // the loop screen has the board to itself
  }
}

/** The finding you act on: the open one, or the one you picked of its group. */
function current(): Finding | null {
  return analysis?.findings.find((f) => f.id === (member ?? selected)) ?? null;
}

/** What the board highlights: the one you picked, or all that the open finding stands for. */
function onBoard(): Finding | null {
  const f = analysis?.findings.find((x) => x.id === selected);
  const g = f ? (member ? current() : together(membersOf(analysis!, f))) : null;
  const marks = g ? stitch.marks(openIds()) : [];
  return g && marks.length ? { ...g, shapes: [...g.shapes, ...marks] } : g;
}

/** Start over with another board (or the first one). */
async function showBoard(a: Analysis): Promise<void> {
  cowork.forget();
  if (setupFlow.active) setupFlow.close();
  if (!$("batchView").hidden) showBatch(false);
  if (loopScreen.active) showLoops(false);
  loopScreen.clear();
  setupFlow.forget();
  selected = member = openNoteType = selectedBeforeBatch = waiving = batchResult = null;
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
  for (const behind of document.querySelectorAll<HTMLElement>(".viewport, .panel")) behind.inert = !!s;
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
    `<span class="layer ${view.showZones ? "on" : "off"}"><button class="eye" data-zones="1" title="${view.showZones ? "Hide" : "Show"} zone fills" aria-pressed="${view.showZones}">${eyeIcon(view.showZones)}</button><span class="lname static">Fills</span></span>
     <button class="layer" data-fit="1" title="Fit board (double-click canvas)">Fit</button>`;
  if (!setHtml(bar, html)) return;
  bar.querySelectorAll<HTMLButtonElement>("button").forEach((b) =>
    b.addEventListener("click", () => {
      const l = b.dataset.layer;
      const eye = b.dataset.eye;
      if (b.dataset.fit) return view.fit();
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
    const detail = open ? " · answers not saved yet" : known;
    return `<button class="srow" data-open-step="${s}"><span class="dot ${done ? "good" : "warn"}"></span><span class="snum">${n}</span>
      <span class="stitle">${title}<span class="muted small">${detail}</span></span><span class="go">${done ? "Edit" : "Review"} ›</span></button>`;
  };
  const open = [p.roles_left, p.stackup_needed, outsideLeft].filter(Boolean).length;
  const asks = guessesBehindMain(a);
  const html = `
    <details class="setupline" ${setupOpen ? "open" : ""}>
      <summary title="What the board is: net roles, stackup, cables, fix parts, fab"><b>${esc(a.board.name)}</b><span class="muted">${a.board.copper_layers.length} layers · ${a.board.thickness} mm</span>
        <span class="sl-state"><span class="dot ${open ? "warn" : "good"}"></span>${open ? `Setup: ${open} of 3 on guesses` : "Setup confirmed"}</span></summary>
      <div class="muted small sc-sub">${p.done ? "Findings use your answers." : "Asked once; findings use guesses until then."} ${a.board.counts.tracks} tracks, ${a.board.counts.vias} vias.</div>
      ${step("roles", 1, !p.roles_left, "Net roles", p.roles_left ? ` · ${p.roles_left} of ${p.roles_total} to review` : " · all confirmed")}
      ${step("stackup", 2, !p.stackup_needed, "Stackup", ` · ${stLabel}`)}
      ${step("outside", 3, !outsideLeft, "Outside world", outsideLeft ? ` · ${outsideLeft} to answer` : ` · cables: ${esc(cables)}${a.setup.enclosure !== "unknown" ? ` · ${a.setup.enclosure} enclosure` : ""}`)}
      <button class="srow" data-parts="1" title="The ground via size and stitching capacitor the fixes are built from"><span class="dot ${partsLine ? "good" : "idle"}"></span><span class="snum">4</span>
        <span class="stitle">Fix parts<span class="muted small"> · ${esc(partsLine || "board's via, generic cap")}</span></span><span class="go">Pick ›</span></button>
      <button class="srow" data-fab="1" title="The fab whose published rules every fix must pass"><span class="dot ${a.fab.build ? "good" : "idle"}"></span><span class="snum">5</span>
        <span class="stitle">Fab<span class="muted small"> · ${esc(fabLine(a))}</span></span><span class="go">Pick ›</span></button>
      <details class="setup-block" ${planesOpen ? "open" : ""}>
        <summary><span class="dot ${stKind}"></span>Reference planes and roles</summary>
        <p>${esc(a.stackup.message)}</p>
        <div class="planes">${planes}</div>
        <div class="chips">${roleChips}</div>
      </details>
      ${leftOut(a)}
    </details>
    ${asks.map((q) => `<button class="ask" data-open-step="${q.step}"><span class="dot warn"></span><span class="atext">${esc(q.text)}</span><span class="go">Check ›</span></button>`).join("")}
    ${notices(a)}`;
  if (!setHtml(el, html)) return;
  el.querySelectorAll<HTMLButtonElement>("[data-note]").forEach((b) => b.addEventListener("click", () => {
    if (!openNotes.delete(b.dataset.note!)) openNotes.add(b.dataset.note!);
    renderSetup();
  }));
  el.querySelector<HTMLDetailsElement>("details.setup-block")!.addEventListener("toggle", (e) => (planesOpen = (e.target as HTMLDetailsElement).open));
  el.querySelectorAll<HTMLButtonElement>("[data-piece-line]").forEach((b) => b.addEventListener("click", () => {
    if (!pieces.on || view.active !== b.dataset.pieceLine) pieces.toggle(b.dataset.pieceLine);
  }));
  el.querySelectorAll<HTMLButtonElement>("[data-open-step]").forEach((b) => b.addEventListener("click", () => openSetup(b.dataset.openStep as Step)));
  el.querySelector<HTMLButtonElement>("[data-parts]")?.addEventListener("click", () => void openParts());
  el.querySelector<HTMLButtonElement>("[data-fab]")?.addEventListener("click", () => pickFab());
  el.querySelector<HTMLDetailsElement>("details.setupline")!.addEventListener("toggle", (e) => {
    if (e.target === e.currentTarget) setupOpen = (e.target as HTMLDetailsElement).open;
  });
}
let setupOpen = false;

/** Guesses the main list rests on: only these are worth a line of their own while Setup is closed. */
function guessesBehindMain(a: Analysis): { step: Step; text: string }[] {
  const open = asking.above(); // asked right below: not worth a second line
  const asked = new Set(open.filter((q) => q.kind === "roles" || q.kind === "ground").flatMap((q) => q.nets));
  const askedRefs = new Set(open.filter((q) => q.kind === "connector").flatMap((q) => q.refs));
  const nets = new Map<string, number[]>(), conns = new Map<string, number[]>();
  const add = (m: Map<string, number[]>, k: string, n: number) => m.set(k, [...new Set([...(m.get(k) ?? []), n])]);
  mainList(a).forEach((row, i) => {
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

/** What is wrong with the input, above the findings. Errors in full; warnings cut to a line each for
 *  what and what to do until clicked (possible isolation starts unfolded), so the findings still start high on the page. */
function notices(a: Analysis): string {
  if (notesFor !== a.board.path) {
    notesFor = a.board.path;
    openNotes = new Set(["possible_isolation"]);
  }
  // an open question says the same and takes the answer: it stands in for the warning
  const asked = new Set(asking.above().map((q) => q.kind));
  const all = (a.warnings ?? []).filter((w) => !(w.code === "possible_isolation" && asked.has("isolation")))
    .map((w) => {
      // confirmed already, for these same nets: the warning holds, but asks for nothing more
      const said = w.code === "possible_isolation" && a.questions?.answered.some((e) => e.kind === "isolation" && e.answer === "isolated" && e.nets.length && e.nets.every((n) => w.message.includes(a.roles[n]?.display || n)));
      return said ? { ...w, message: w.message.replace("; please confirm.", ". You answered that they must stay isolated.") } : w;
    });
  if (a.provisional && !asked.has("stackup")) all.push({ code: "provisional", severity: "warning", message: "The stackup is a placeholder, so height-based measures are withheld.", action: "Confirm the stackup to score them." });
  const warn = all.filter((w) => w.severity === "warning");
  const text = (w: (typeof all)[number]) => `${esc(w.message)}${w.action ? ` <span class="todo">${esc(w.action)}</span>` : ""}`;
  const errors = all.filter((w) => w.severity === "error").map((w) => `<div class="banner bad" role="alert">${text(w)}</div>`);
  const rows = warn.map((w) => {
    const open = openNotes.has(w.code);
    return `<button class="note ${open ? "open" : ""}" data-note="${esc(w.code)}" aria-expanded="${open}" title="${open ? "Show less" : "Show all of it"}"><span class="ntext">${w.code === "kicad_too_old" ? "<b>Fixes and moves are off for this board.</b> " : ""}${esc(w.message)}</span>${w.action ? `<span class="ntext todo">${esc(w.action)}</span>` : ""}</button>`;
  });
  return errors.join("") + (rows.length ? `<div class="notes">${rows.join("")}</div>` : "");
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
  close: () => showSetup(false),
  highlightNets: showNets,
});

/** These nets alone, with some of the board around them. */
function showNets(nets: string[]) {
    const b = view.netBounds(nets);
    // pad short nets so there is context around them
    const bbox = b ? [b[0] - 6, b[1] - 6, b[2] + 6, b[3] + 6] : null;
    view.setFinding({ nets, shapes: [], bbox } as unknown as Finding, true);
}

function showSetup(on: boolean) {
  $("setupView").hidden = !on;
  for (const id of PANEL_PARTS) $(id).hidden = on;
  (document.querySelector(".findings-head") as HTMLElement).hidden = on;
  if (!on) {
    view.setFinding(onBoard());
    renderAll();
  }
}

function openSetup(step: Step, net = "") {
  selected = member = null;
  view.setFinding(null);
  showSetup(true);
  document.querySelector(".panel")!.scrollTop = 0;
  setupFlow.open(step, net); // brings the net into view
}

async function saveSetup(patch: SetupPatch): Promise<boolean> {
  const before = analysis;
  const top = (a: Analysis | null) => a && mainList(a).map((f) => f.group?.id ?? f.id).join();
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
  const card = document.getElementById(`q-${id}`)?.closest<HTMLElement>("li.finding");
  if (card && card.dataset.id !== selected) select(card.dataset.id!, true);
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
  else if (d.qshow && q) select(null), showNets(q.nets);
  else if (d.qloop && q) showLoops(true, analysis.findings.find((f) => f.check === "hot_loop" && f.extra?.loop_id && q.waiting.includes(f.merged_into ?? f.id))?.extra?.loop_id as string | undefined);
});

// ---- stitching capacitors ----------------------------------------------------------------

const stitch = new CapsBlock({
  esc,
  findings: () => analysis?.findings ?? [],
  name: (n) => analysis?.roles[n]?.display ?? n,
  off: () => tooOld() || (writing() ? `${writing()!.what} is still going on` : sync === "stale" || sync === "unreadable" ? "The board changed on disk; analyse it again first" : ""),
  ask,
  toast,
  pickPart: () => void openParts(),
  goTo: (id) => select(id, true),
  question: (net) => analysis?.questions?.open.find((q) => (q.kind === "roles" || q.kind === "ground") && q.nets.includes(net))?.id ?? null,
  sayRole: (net) => openSetup("roles", net),
  soon: () => pollSoon(),
  changed: () => {
    renderCaps();
    renderFindings();
    if (selected && !loopScreen.active && !setupFlow.active && $("batchView").hidden && !cowork.showing) view.setFinding(onBoard());
  },
});

function renderCaps() {
  const el = $("capsBox");
  if (!inUse(el, renderCaps)) setHtml(el, analysis ? stitch.html() : "");
}

/** The findings the open card is about: the one you picked, or its whole group. */
function openIds(): string[] {
  const row = analysis?.findings.find((f) => f.id === selected);
  return member ? [member] : row ? membersOf(analysis!, row).map((m) => m.id) : [];
}

// ---- findings list ---------------------------------------------------------------------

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
      <div class="ba">
        <span class="muted">${esc(p.metric_name)}</span>
        <b class="before">${fmtNum(p.before)} ${esc(p.unit)}</b><span class="arrow">→</span><b class="${improved && !over ? "after" : over ? "warn-text" : ""}">${fmtNum(p.after)} ${esc(p.unit)}</b>
        ${p.also ? `<span class="muted">${esc(p.also.metric_name)} ${fmtNum(p.also.before)} → ${fmtNum(p.also.after)} ${esc(p.also.unit)}</span>` : ""}
        ${over ? `<span class="tag warn">still above ${fmtNum(f.threshold)}</span>` : ""}
        <span class="seg-group"><button class="seg ${showBefore ? "on" : ""}" data-act="before">Before</button><button class="seg ${showBefore ? "" : "on"}" data-act="after">After</button><kbd>b</kbd></span>
      </div>
      ${notes.length ? `<ul class="assume">${notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}
      <div class="actions decide">
        ${old && !acc ? "" : `<button class="btn ${acc ? "" : "primary"}" data-act="${acc ? "unaccept" : "accept"}" ${p.drc === "passed" || acc ? "" : `disabled title="${p.drc === "unavailable" ? "It could not be checked, so it cannot be accepted" : "Waiting for the check"}"`}>${acc ? "Remove from batch" : "Accept"} <kbd>a</kbd></button>`}
        <button class="btn" data-act="skip">Skip <kbd>x</kbd></button>
        <button class="btn" data-act="waive">Waive… <kbd>w</kbd></button>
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
function metricLine(f: Finding, metric: string, limit: string): string {
  if (f.extra?.not_measured && f.metric_value >= 99) return `${esc(f.metric_name)}: ${esc(String(f.extra.not_measured))}`;
  const rc = f.extra?.reference_change;
  if (f.check === "return_gap" && rc) {
    const gap = Number(f.extra?.gap_mm ?? 0);
    return gap >= 0.05 ? `over a gap <b>${fmtNum(gap)} mm</b> + reference change` : "reference change, no gap";
  }
  return `${esc(f.metric_name)} <b>${metric}</b>${limit}`;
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
  return `<div class="also" title="${esc(row.group?.note ?? "")}">also ${rest.join(", ")}</div>`;
}

/** The tag of findings whose fix is in the batch: green only when every such fix passed. */
function batchTag(inBatch: Finding[]): string {
  const at = inBatch.map((m) => (tooOld() ? "unavailable" : (m.preview?.drc ?? "unavailable")));
  if (at.every((d) => d === "passed")) return `<span class="tag good">in batch</span>`;
  return at.includes("unavailable") ? `<span class="tag off">in batch, not checked</span>` : `<span class="tag warn">in batch, checking…</span>`;
}

/** The findings of one fault, to look at one by one. */
function memberPicker(row: Finding, group: Finding[]): string {
  if (group.length < 2) return "";
  const line = (id: string, on: boolean, text: string) => `<button class="mem ${on ? "on" : ""}" data-member="${id}" aria-pressed="${on}">${text}</button>`;
  return `<div class="members"><div class="muted small">One fault, ${group.length} findings. All are drawn; pick one to see it alone and its fix.</div>
    ${line("", !member, `<b>All ${group.length}</b>`)}
    ${group.map((m) => line(m.id, member === m.id, `<b>${esc(memberName(row, m))}</b> <span class="muted">${esc(m.metric_name.split(" (")[0])}</span> ${esc(reading(m))}${m.decision === "accepted" ? ` ${batchTag([m])}` : m.preview?.drc === "passed" ? ' <span class="tag fixtag">fix ready</span>' : ""}`)).join("")}</div>`;
}

/** ``n``: its place in the main list; 0 for a note. */
function findingCard(row: Finding, n: number): string {
  const open = row.id === selected;
  const group = membersOf(analysis!, row);
  const f = (open && group.find((m) => m.id === member)) || row; // what the body is about
  const metric = `${fmtNum(row.metric_value)}${row.metric_unit ? " " + row.metric_unit : ""}`;
  const limit = row.threshold != null && row.threshold > 0 ? ` <span class="muted">/ ${fmtNum(row.threshold)}</span>` : "";
  const conf = Math.round(f.confidence * 100);
  const fixes = group.map((m) => m.preview).filter((p) => !!p);
  const badge =
    group.some((m) => m.decision === "accepted")
      ? batchTag(group.filter((m) => m.decision === "accepted"))
      : fixes.length
        ? fixes.some((p) => p!.drc === "passed")
          ? `<span class="tag fixtag">fix ready</span>`
          : fixes.every((p) => p!.drc === "unavailable") || tooOld()
            ? `<span class="tag off">fix not checked</span>`
            : `<span class="tag warn">checking fix…</span>`
        : group.some(asking.held)
          ? `<span class="tag warn">fix waits for an answer</span>`
          : "";
  const canMove = !tooOld() && f.item_uuids.length > 0 && ["return_gap", "edge_decap", "switch_node", "return_via"].includes(f.check);
  const traces = view.trackLayers(f.item_uuids); // none: there is nothing to reroute
  const all = view.trackLayers(group.flatMap((m) => m.item_uuids));
  const layers = all.length ? all : [...new Set(group.flatMap((m) => m.layers))];
  const chips = layers
    .map((l) => `<span class="tag lchip" title="${all.length ? `The traces of this finding are on ${esc(layers.join(" and "))}` : "Layer of this finding"}"><i style="background:${layerColor(l)}"></i>${esc(l)}</span>`)
    .join("");
  const off = kicadOff ? "disabled" : "";
  const tools = f.item_uuids.length
    ? `<div class="ftools">
        ${traces.length ? `<button class="btn sm" data-act="reroute" ${off} title="KiCad zooms there, highlights the net, shows only its layers and the plane under it, and outlines the plane gaps on User.Comments; you route it, save, and the advisor checks it">Reroute in KiCad <kbd>r</kbd></button>
        <button class="btn sm" data-act="ripup" ${off} title="As Reroute, and the segments over a gap are taken up so KiCad's ratsnest shows what to route (Ctrl+Z in KiCad puts them back)">Take up &amp; reroute <kbd>t</kbd></button>` : ""}
        ${canMove ? `<button class="btn sm" data-act="move" title="Switch to Move: drag a trace sideways, or a via (its trace ends follow), or nudge with the arrow keys">Move <kbd>m</kbd></button>` : ""}
        <button class="btn sm" data-act="kicad" ${off} title="Select these items in KiCad and zoom to them">Show in KiCad <kbd>s</kbd></button>
        ${kicadOff ? `<div class="small muted toolnote">${esc(kicadOff)}</div>` : ""}
      </div>`
    : "";
  return `<li class="finding ${open ? "open" : ""} ${n ? "" : "isnote"} ${group.some((m) => m.decision === "accepted") ? "accepted" : ""}" data-id="${row.id}">
    <div class="fhead" role="button" tabindex="0" data-head aria-expanded="${open}">
      ${n ? `<span class="rank" title="Place in the main list">${n}</span>` : `<span class="rank" title="A note"></span>`}
      <div class="ftitle">
        <div class="t" title="${open ? "" : esc(row.title)}">${esc(row.title)}</div>
        ${alsoLine(row, group)}
        <div class="meta">
          <span class="metric">${metricLine(row, metric, limit)}</span>
          ${chips}
          ${badge}
          ${conf < 60 ? `<span class="tag lowconf" title="How sure the inputs are (net roles, assumed connectors). Confirm the board to raise it.">guessed inputs</span>` : ""}
        </div>
      </div>
    </div>
    ${asking.card(row)}
    ${
      open
        ? `<div class="fbody">
      ${memberPicker(row, group)}
      ${member ? `<div class="mtitle">${esc(f.title)}</div>` : ""}
      ${f.check === "hot_loop" && f.extra?.loop_id ? `<div class="loopref small"><span>${f.extra.loop === "confirmed" ? "You confirmed this path." : f.extra.loop === "note" ? "You said its length is fine." : f.extra.loop === "estimate" ? "No path was found: this is an estimate." : "The tool guessed this path."}</span><button class="btn sm" data-act="loop">Check the loop <kbd>l</kbd></button></div>` : ""}
      ${tools}
      ${moveEffect(f)}
      ${f.preview ? previewBlock(f) : asking.held(f) ? asking.waits(f, row) : `<div class="fix"><span class="label">${f.fix_kind === "flag" ? "What to do" : "Suggested fix"}</span>${esc(f.fix)}</div>`}
      ${stitch.card(member ? [f] : group)}
      ${waiving === row.id ? waiveBox(row.id) : ""}
      <p class="expl">${esc(f.explanation)}</p>
      ${f.assumptions.length ? `<ul class="assume">${f.assumptions.map((a) => `<li>${esc(a)}</li>`).join("")}</ul>` : ""}
      <div class="ffoot">
        <span class="why muted small" title="${esc(f.check_title)}: ${esc(f.rank_note)}">${row.list_reason ? `${n ? "Listed because" : "A note because"}: ${esc(row.list_reason)}` : esc(f.check_title)} · inputs ${conf}%</span>
        ${f.preview ? "" : `<button class="linkbtn small" data-act="skip">Skip</button><button class="linkbtn small" data-act="waive">Waive…</button>`}
      </div>
    </div>`
        : ""
    }
  </li>`;
}

/** The cards on the page, in order: the main list, then the notes of the type you opened. */
function visibleFindings(): Finding[] {
  if (!analysis) return [];
  return [...mainList(analysis), ...(noteTypes(analysis).find((t) => t.type === openNoteType)?.findings ?? [])];
}

function renderDismissed() {
  const el = $("dismissed");
  if (!analysis) return void setHtml(el, "");
  if (inUse(el, renderDismissed)) return;
  const gone = analysis.findings.filter((f) => !undecided(f) && !(f.merged_into && !undecided(rowOf(analysis!, f.id)!)));
  if (!gone.length) return void setHtml(el, "");
  const waived = gone.filter((f) => f.decision === "waived").length;
  const html = `<details class="dismissed" ${showDismissed ? "open" : ""}>
      <summary>${waived ? `${waived} waived` : ""}${waived && gone.length - waived ? " · " : ""}${gone.length - waived ? `${gone.length - waived} skipped` : ""}</summary>
      <ul>${gone
        .map(
          (f) => `<li data-id="${f.id}"><div><b>${esc(f.title)}</b>
          <div class="muted small">${f.decision === "waived" ? `Waived: “${esc(f.waiver!.reason)}” · ${new Date(f.waiver!.at * 1000).toLocaleDateString()}` : "Skipped for now, until you restore it or the advisor is restarted."}</div></div>
          <button class="btn tiny" data-undo="${f.decision === "waived" ? "unwaive" : "unskip"}">Restore</button></li>`,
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
  const trims: BoardView["trims"] = [];
  for (const f of analysis.findings) {
    if (!f.preview) continue;
    const accepted = f.decision === "accepted";
    const isSel = f.id === (member ?? selected) || (!member && !!selected && f.merged_into === selected);
    if (!accepted && !isSel) continue;
    if (isSel && showBefore) continue;
    const p = f.preview;
    for (const v of p.vias) g.push({ at: v.at, size: v.size, drill: v.drill, accepted, note: v.note });
    for (const t of p.tracks) tracks.push({ start: t.start, end: t.end, width: t.width, accepted });
    const v = p.variants[p.chosen];
    if (v) for (const e of v.edits) trims.push({ fill: e.fill, removed: e.removed, outline: e.outline, accepted });
  }
  if (!showBefore) {
    const c = stitch.copper(openIds());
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

async function decideOn(id: string, action: string, reason = "") {
  try {
    const f = analysis?.findings.find((x) => x.id === id);
    const place = visibleFindings().findIndex((x) => x.id === id);
    // one fault is skipped, waived and restored whole; a fix belongs to one of its findings
    const whole = f && !f.merged_into && /skip|waive/.test(action) ? membersOf(analysis!, f).map((m) => m.id) : [];
    await adopt(await api.decide(id, action, reason, null, whole));
    if (!analysis) return;
    if (action === "waive") waiveDraft.delete(id);
    if (waiving === id) waiving = null;
    const msg: Record<string, string> = {
      accept: `Added to the batch. ${plural(analysis.batch.items.length, "fix", "fixes")}, ${counts(analysis.batch)} so far.`,
      unaccept: "Removed from the batch.",
      skip: "Skipped for now. Restore it at the end of the list.",
      unskip: "Restored.",
      waive: "Waived, with your reason kept in the project file.",
      unwaive: "Waiver removed.",
    };
    toast(msg[action] ?? "Saved.");
    if ((action === "skip" || action === "waive") && f && selected === f.id) {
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
  const list = $("findings");
  if (!analysis) {
    setHtml(list, "");
    $("count").textContent = "";
    renderCoverage();
    return;
  }
  // a waiver being typed holds the list still; everything else is redrawn around the focus
  if (inUse(list, renderFindings, !waiving)) return;
  const main = mainList(analysis);
  const types = noteTypes(analysis);
  if (!types.some((t) => t.type === openNoteType)) openNoteType = null;
  const open = types.find((t) => t.type === openNoteType);
  $("count").textContent = main.length ? `${main.length} worth a look` : "";
  renderCoverage();
  const nNotes = types.reduce((n, t) => n + t.findings.length, 0);
  const notesHtml = nNotes
    ? `<li class="notehead"><div><b>Notes</b> <span class="muted">${nNotes}, each says why it is not above</span></div>
        <div class="ntypes">${types.map((t) => `<button class="ntype" data-notes="${t.type}" aria-expanded="${t === open}">${esc(t.title)} <b>${t.findings.length}</b></button>`).join("")}</div></li>`
    : "";
  const fresh = setHtml(
    list,
    (main.length ? main.map((f, i) => findingCard(f, i + 1)).join("") : nothingFound(analysis)) + notesHtml + (open ? open.findings.map((f) => findingCard(f, 0)).join("") : ""),
  );
  if (fresh) bindFindings(list);
  if (selected !== scrolledTo) {
    scrolledTo = selected;
    list.querySelector("li.open")?.scrollIntoView({ block: "nearest" });
  }
  renderDismissed();
  renderBatchBar();
  updateGhosts();
}
let scrolledTo: string | null = null; // the finding last scrolled to: a refresh must not scroll back to it

function openWaiver(id: string) {
  waiving = id;
  renderFindings();
  $("waiveReason")?.focus();
}

function bindFindings(list: HTMLElement) {
  list.querySelectorAll<HTMLButtonElement>("[data-notes]").forEach((b) =>
    b.addEventListener("click", () => {
      openNoteType = openNoteType === b.dataset.notes ? null : b.dataset.notes!;
      const f = analysis?.findings.find((x) => x.id === selected);
      if (f && !inMain(f) && typeOf(f) !== openNoteType) select(null);
      else renderFindings();
    }),
  );
  list.querySelectorAll<HTMLButtonElement>("[data-member]").forEach((b) =>
    b.addEventListener("click", () => {
      member = b.dataset.member || null;
      showBefore = false;
      view.setFinding(onBoard(), true);
      renderFindings();
    }),
  );
  list.querySelectorAll<HTMLLIElement>("li.finding").forEach((li) => {
    const head = li.querySelector<HTMLElement>(".fhead")!;
    const toggle = () => select(li.dataset.id === selected ? null : li.dataset.id!, true);
    head.addEventListener("click", toggle);
    head.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault();
      toggle();
    });
    li.querySelectorAll<HTMLButtonElement>("[data-act]").forEach((b) =>
      b.addEventListener("click", (e) => {
        e.stopPropagation();
        const row = analysis?.findings.find((x) => x.id === li.dataset.id);
        const f = row?.id === selected ? current() : row;
        if (!f || !row) return toast("This finding is no longer in the analysis: the board has changed.", "error");
        const act = b.dataset.act!;
        if (act === "loop") showLoops(true, f.extra?.loop_id as string);
        else if (act === "zoom" && f.bbox) view.zoomTo(f.bbox);
        else if (act === "move") {
          moves.setTool("move"); // the finding is already framed: keep the view
        }
        else if (act === "roles") openSetup("roles");
        else if (act === "fab") pickFab();
        else if (act === "kicad") showInKiCad(member ? f : onBoard() ?? f);
        else if (act === "reroute" || act === "ripup") rerouteInKiCad({ finding: f, ripUp: act === "ripup" });
        else if (act === "variant") chooseVariant(f, Number(b.dataset.v));
        else if (act === "before" || act === "after") {
          showBefore = act === "before";
          updateGhosts();
          renderFindings();
        } else if (act === "waive") {
          openWaiver(row.id);
        } else if (act === "waive-cancel") {
          waiveDraft.delete(row.id);
          waiving = null;
          renderFindings();
        } else if (act === "waive-save") {
          const reason = ($("waiveReason") as HTMLInputElement).value.trim();
          if (!reason) return toast("A waiver needs a short reason.", "error");
          decideOn(row.id, "waive", reason);
        } else decideOn(act === "skip" ? row.id : f.id, act);
      }),
    );
  });
  $<HTMLInputElement>("waiveReason")?.addEventListener("input", (e) => waiving && waiveDraft.set(waiving, (e.target as HTMLInputElement).value));
  $<HTMLInputElement>("waiveReason")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") (list.querySelector('[data-act="waive-save"]') as HTMLButtonElement).click();
    if (e.key === "Escape") (list.querySelector('[data-act="waive-cancel"]') as HTMLButtonElement).click();
  });
}

function select(id: string | null, zoom = false) {
  const row = analysis ? rowOf(analysis, id) : null;
  if (row?.id !== selected) {
    showBefore = false;
    waiving = null;
  }
  selected = row?.id ?? null;
  member = row && id !== row.id ? id : null; // asked for one of a group: open the group at it
  if (row && !inMain(row)) openNoteType = typeOf(row);
  view.setFinding(onBoard(), zoom);
  renderFindings();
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
       Save with <kbd>Ctrl+S</kbd> and the advisor checks the result.</div>`;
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
  try {
    const r = await api.kicadSelect(f.item_uuids);
    toast(
      r.selected
        ? `Selected ${plural(r.selected, "item")} in KiCad${r.zoomed ? " and zoomed to them" : ""}.`
        : "KiCad found none of these items. Is the open board the same, saved version?",
    );
  } catch (e) {
    toast(String((e as Error).message), "error");
  }
  refreshKiCad();
}

function renderFoot() {
  if (!analysis) return ($("foot").innerHTML = "");
  const t = analysis.timings;
  const errs = analysis.errors.map((e) => `<div class="err">Check failed: ${esc(e.check)}: ${esc(e.error)}</div>`).join("");
  $("foot").innerHTML = `${errs}
    <div>Analysed in ${t.total_s.toFixed(1)} s (reading ${t.load_s.toFixed(1)} s). Rankings order the list; they do not predict a compliance test result.</div>`;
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
    return `<span class="dot warn"></span><span class="small muted" title="${esc(p.now.length ? `KiCad is checking: ${p.now.join("; ")}` : "")}">${esc(what)} · ${howLong(p)}</span> <button class="linkbtn small" data-stop-check title="What is being checked then counts as not checked, never as passed">Stop</button>`;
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

function renderBatchBar() {
  const el = $("batchBar");
  if (!analysis || !$("batchView").hidden || setupFlow.active || loopScreen.active) return (el.hidden = true);
  if (inUse(el, renderBatchBar)) return;
  const b = analysis.batch;
  const fixes = analysis.findings.filter((f) => f.preview && f.decision !== "waived").length;
  const nm = moves.approved.length;
  el.hidden = !fixes && !b.items.length && !b.history.length && !nm;
  const what = [b.items.length ? `${plural(b.items.length, "fix", "fixes")} · ${counts(b)}` : "", nm ? plural(nm, "move") : ""].filter(Boolean).join(" + ");
  const html = `<div class="bb-main">
      <div><b>Batch</b> <span class="muted">${what || "empty"}</span></div>
      <button class="btn ${b.items.length || nm ? "primary" : ""}" id="openBatch">Review batch ›</button>
    </div>
    <div class="bb-check">${checkLine()}</div>`;
  if (setHtml(el, html)) $("openBatch").addEventListener("click", () => showBatch(true));
}

function showBatch(on: boolean) {
  $("batchView").hidden = !on;
  $("movesPanel").hidden = on; // the batch screen lists the moves itself
  if (!on) moves.render();
  if (on && moves.tool !== "view") moves.setTool("view");
  for (const id of PANEL_PARTS) if (id !== "batchBar") $(id).hidden = on;
  (document.querySelector(".findings-head") as HTMLElement).hidden = on;
  if (on) {
    selectedBeforeBatch = selected;
    viewBeforeBatch = { scale: view.scale, ox: view.ox, oy: view.oy, fitted: view.fitted };
    document.querySelector(".panel")!.scrollTop = 0;
    selected = null;
    view.setFinding(null);
    renderBatch();
    const boxes = [
      ...(analysis?.batch.items ?? []).map((i) => analysis!.findings.find((f) => f.id === i.finding_id)?.bbox),
      ...moves.approved.map((m) => moveBox(m.id)),
    ].filter(Boolean) as number[][];
    if (boxes.length) view.zoomTo([Math.min(...boxes.map((b) => b[0])), Math.min(...boxes.map((b) => b[1])), Math.max(...boxes.map((b) => b[2])), Math.max(...boxes.map((b) => b[3]))], 0.15);
  }
  renderBatchBar();
  updateGhosts();
  if (!on) {
    // back where you were: the finding you had open, without moving the view
    selected = selectedBeforeBatch;
    if (viewBeforeBatch) Object.assign(view, viewBeforeBatch);
    viewBeforeBatch = null;
    view.setFinding(onBoard());
    renderAll();
  }
}
let selectedBeforeBatch: string | null = null;
let viewBeforeBatch: { scale: number; ox: number; oy: number; fitted: boolean } | null = null;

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
  if (!analysis || el.hidden || inUse(el, renderBatch)) return;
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
        ${h.target === "board" && !h.rolled_back ? `<button class="btn tiny" data-rollback="${h.id}" ${wait}>Roll back this batch</button>` : ""}
      </li>`,
    )
    .join("");
  const html = `
    <div class="setup-top"><button class="linkbtn" id="batchBack">‹ Findings</button><span class="muted small">${checkLine()}</span></div>
    <h3>Batch</h3>
    ${job ? `<div class="banner warn wprogress" role="status"><span class="spinner tiny"></span> <b>${esc(job.what)}</b> <span id="wStep"></span>${lastStatus.check?.progress?.what === "write" ? ` <button class="linkbtn" data-stop-check title="Nothing is written then">Stop</button>` : ""}</div>` : ""}
    ${batchResult ? `<div class="banner ${batchResult.ok ? "ok" : "bad"}" role="status">${esc(batchResult.text)}</div>` : ""}
    <p class="muted small">${mv.length && !b.items.length ? "Your moves" : mv.length ? "Accepted fixes and your moves" : "Accepted fixes"}, applied together in one write. The whole batch is checked once more first, against this project's rules${analysis.fab.build ? ` and ${esc(analysis.fab.fab!)}'s published rules` : " (no fab is picked)"}; a fix that clashes is held back, and a move that does stops the write.</p>
    ${b.items.length ? `<h4>Fixes</h4><ol class="blist">${items}</ol>` : mv.length ? "" : `<p class="muted">Nothing accepted yet. Open a finding marked <span class="tag fixtag">fix ready</span> and press Accept, or drag a trace with Move (<kbd>m</kbd>).</p>`}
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
            ? `KiCad has ${esc(name)} open in a window the advisor cannot reach (another board is in front, or the KiCad API is off), so it cannot reload it after writing. Write to a copy, or switch KiCad to this board with the KiCad button at the top.`
            : `A restore point of the board is saved in ${esc(name)}-emc-restore/ first. After writing, open the board in KiCad and press B to refill zones.`
      }${ready || job ? "" : tooOld() ? " Nothing can be written, because nothing can be checked on this board." : mv.some((m) => m.drc === "failed") ? " Undo the moves that break a rule first." : mv.some((m) => m.drc === "unchecked") || b.items.some((i) => i.drc === "unavailable") ? " Something here could not be checked, so nothing can be written." : " Waiting for the checks to finish."}</p>
    </div>`
        : ""
    }
    ${canReload ? `<div class="row"><button class="btn" id="refillKicad" ${wait} title="KiCad refills every zone and saves; the advisor then re-reads the board">Refill zones in KiCad</button></div>` : ""}
    ${lastStatus.copy_exists ? `<div class="row"><button class="btn" id="openCopy" ${wait}>Open ${esc(name)}-emc.kicad_pcb in KiCad</button></div>` : ""}
    ${hist ? `<h4>Applied batches</h4><ul class="bhist">${hist}</ul>` : ""}`;
  const fresh = setHtml(el, html);
  showProgress();
  if (!fresh) return;
  $("batchBack").addEventListener("click", () => showBatch(false));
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
  el.querySelectorAll<HTMLButtonElement>("[data-rollback]").forEach((x) =>
    x.addEventListener("click", () => {
      if (!confirm("Undo this batch on the board (its vias, tracks, moves and zone edits)? Other changes made since are kept.")) return;
      void write("Rolling back the batch", async () => {
        const before = analysis;
        const r = (await api.rollback(x.dataset.rollback!)) as Analysis & { rollback?: Record<string, unknown> };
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
        return `Batch rolled back: ${changed(before, analysis)}. Refill zones in KiCad (B).`;
      });
    }),
  );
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
    batchResult = { ok: true, text: await run() };
  } catch (e) {
    batchResult = { ok: false, text: (e as Error).message };
  }
  await moves.load();
  await pollOnce().catch(() => {});
  clearInterval(tick);
  myWrite = null;
  if ($("batchView").hidden) toast(batchResult.text, batchResult.ok ? "info" : "error");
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
       <button class="btn sm" data-seen>OK</button>`
    : "");
  if (fresh)
    el.querySelector("[data-seen]")?.addEventListener("click", async () => {
      await moveApi.droppedSeen().catch(() => {}); // e.g. the server was restarted: there is nothing left to forget
      moves.dropped = lostMoves = [];
      renderDropped();
      void moves.load();
    });
}

// ---- sync with the file on disk ------------------------------------------------------------

/** What is known about the file. "ok" only while the server confirms it; nothing else turns it green. */
type Sync = "unknown" | "ok" | "busy" | "stale" | "unreadable" | "offline" | "other";
let sync: Sync = "unknown";
let syncWhy = "";

function setSync(s: Sync, why = "") {
  sync = s;
  syncWhy = why;
  renderSync();
}

function renderSync() {
  const pill = $("syncPill");
  if (!analysis && sync !== "offline") return (pill.hidden = true);
  pill.hidden = $("followBox").hidden = false;
  if (inUse(pill, renderSync)) return;
  const at = analysis ? new Date(analysis.analysed_at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
  const auto = ` <label class="auto" title="Re-analyse by itself when the board file changes"><input type="checkbox" id="autoBox" ${autoReanalyse ? "checked" : ""}/> auto</label>`;
  const again = (label: string) => ` <button class="linkbtn" id="reBtn">${label}</button>`;
  const text = (long: string, short: string) => `<span class="long">${long}</span><span class="short">${short}</span>`;
  const job = writing();
  const [cls, title, html] =
    sync === "offline"
      ? ["muted", "It is not known whether this still matches the board file. If the server was stopped, start it again: python -m emc_advisor serve <board>. This page reconnects by itself.", text("Advisor server does not answer", "No server")]
      : sync === "other"
        ? ["warn", "Another window opened another board", text("Another board is open in the advisor", "Other board")]
        : job
          ? ["warn", "", text(`${esc(job.what)}…`, "Writing…")]
          : sync === "busy"
            ? ["warn", "", text("Board file changed, re-analysing…", "Re-analysing…")]
            : sync === "stale"
              ? ["bad", "What is shown is from before the change", text(`Board changed on disk${syncWhy ? ": " + esc(syncWhy) : ""}`, "Changed") + again("Re-analyse") + auto]
              : sync === "unreadable"
                ? ["bad", `${syncWhy}. What is shown is the last version that could be read (${at}). The file is read again when it changes.`, text("Board file cannot be read", "Unreadable") + again("Try again") + auto]
                : sync === "ok"
                  ? ["good", "Matches the last saved file. Unsaved edits in KiCad are not seen until you save.", text(`Matches saved board · ${at}`, `Saved ${at}`) + auto]
                  : ["muted", "", "Checking…"];
  pill.className = `pill ${cls}`;
  pill.title = title;
  if (!setHtml(pill, html)) return;
  $("reBtn")?.addEventListener("click", reanalyse);
  $("autoBox")?.addEventListener("change", (e) => {
    autoReanalyse = (e.target as HTMLInputElement).checked;
    localStorage.setItem("emc.auto", autoReanalyse ? "1" : "0");
    renderSync();
  });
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
      document.querySelector("dialog[open], .blocking:not([hidden])") || !$("kicadPop").hidden
        ? "a dialog is open"
        : setupFlow.active
          ? "the setup is open"
          : !$("batchView").hidden
            ? "the batch is open"
            : moves.tool !== "view"
              ? "a move is open"
              : waiving
                ? "a waiver is being written"
                : answering
                  ? "an answer is being worked out"
                  : "",
    loopOpen: () => (loopScreen.active ? (loopScreen.at ?? "") : null),
    clear: () => {
      if (setupFlow.active) setupFlow.close();
      if (!$("batchView").hidden) showBatch(false);
      if (moves.tool !== "view") moves.setTool("view");
      if (loopScreen.active) showLoops(false);
    },
    select: (id) => select(id),
    shape: onBoard,
    preview: (before) => {
      const f = current();
      if (!f?.preview) return false;
      showBefore = before;
      updateGhosts();
      renderFindings();
      return true;
    },
    loop: (id) => (loopScreen.active ? loopScreen.open(id) : showLoops(true, id)),
    layersChanged: () => {
      renderLayerBar();
      renderPointer(lastStatus);
    },
    remember: () => {
      const was = { selected, member, showBefore, openNoteType, scrolledTo, loop: loopScreen.active ? loopScreen.at : undefined, top: document.querySelector(".panel")!.scrollTop };
      return () => {
        if (loopScreen.active && was.loop === undefined) showLoops(false);
        const at = analysis && was.selected ? rowOf(analysis, was.selected) : null; // it may be gone since
        ({ showBefore, openNoteType } = was);
        waiving = null;
        selected = at?.id ?? null;
        member = at ? was.member : null;
        scrolledTo = selected; // the panel goes back to where it was, not to the card
        if (was.loop !== undefined) showLoops(true, was.loop ?? undefined);
        else view.setFinding(onBoard());
        renderFindings();
        updateGhosts();
        changes.render();
        document.querySelector(".panel")!.scrollTop = was.top;
      };
    },
  },
  $("claudeLine"),
  [$<HTMLInputElement>("followTop"), $<HTMLInputElement>("followLine")],
);

/** Ask the server where things stand, and catch up. */
let pointer: Pointer | null = null;
const pointersClosed = new Set<string>(); // session and number of those you dismissed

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
  const id = p.id.slice(2), gone = () => toast(`${p.label} is not on the board as it is now`);
  if (setupFlow.active) setupFlow.close();
  if (!$("batchView").hidden) showBatch(false);
  if (p.id.startsWith("l:")) {
    if (!loopScreen.has(id)) return gone();
    if (loopScreen.active) loopScreen.open(id);
    else showLoops(true, id);
    return;
  }
  if (loopScreen.active) showLoops(false);
  if (p.id.startsWith("f:")) return analysis?.findings.some((f) => f.id === id) ? select(id, true) : gone();
  if (p.bbox?.length === 4 && p.bbox.every(Number.isFinite)) view.zoomTo(p.bbox);
  else gone();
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
  if (s.session !== analysis.session && moves.approved.length) {
    // the server was restarted: it knows nothing of the moves shown here
    const lost = moves.approved.map((m) => ({ id: m.id, kind: m.kind, layer: m.layer, name: m.name ?? m.net, note: m.note, reason: "the advisor server was restarted" }));
    await moves.load();
    lostMoves = [...lostMoves, ...lost.filter((d) => !moves.approved.some((m) => m.id === d.id))];
    renderDropped();
  }
  if (s.writing) renderSync();
  else if (s.stale && s.caps?.job && !s.caps.job.can_stop) setSync("busy"); // the server analyses the board it has just written
  else if (s.unreadable) setSync("unreadable", s.unreadable);
  else if (s.stale && autoReanalyse) await reanalyse();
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
  if (seen(before) !== seen(s)) {
    renderBatchBar();
    renderBatch();
    loopScreen.render();
  }
}

/** Something was just changed on the server: look now instead of at the next turn. */
function pollSoon() {
  clearTimeout(pollTimer);
  pollTimer = window.setTimeout(poll, 50);
}

async function poll() {
  if (!reanalysing && !loading) {
    try {
      await pollOnce();
    } catch {
      if (sync === "ok") setSync("unknown"); // the pill already says it if the server is away
    }
  }
  clearTimeout(pollTimer);
  pollTimer = window.setTimeout(poll, writing() || stitch.lively || lastStatus.reranking === "running" ? 1000 : 2000);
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
  try {
    const r = await api.kicadSwitch(beside);
    if (r.needs === "choice") {
      const other = r.open_board!;
      pop.innerHTML = `<div class="small"><b>KiCad has ${esc(other)} open.</b> Switching KiCad to ${esc(r.project ?? analysis.board.name)} closes it; KiCad asks first if anything is unsaved.</div>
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

async function refreshKiCad() {
  const pill = $("kicadPill");
  try {
    const k = await api.kicadStatus();
    setKicadOff(
      !k.connected
        ? "KiCad is not connected: open this board in KiCad (button at the top) to reroute it or show items there."
        : !k.open_board
          ? "KiCad has no board open: open this one (button at the top) to reroute it or show items there."
          : analysis && k.same_board === false
            ? `KiCad shows ${k.open_board}, not this board. Click the KiCad button at the top to switch it first.`
            : "",
    );
    const name = analysis ? `${analysis.board.name}.kicad_pcb` : "the board";
    if (!k.connected) {
      pill.className = "pill muted clickable";
      setHtml(pill, `<span class="long">KiCad: not connected</span><span class="short">KiCad off</span>`);
      pill.title = `Click to open ${name} in KiCad. ${k.message ?? ""}`;
    } else if (!k.open_board) {
      pill.className = "pill muted clickable";
      setHtml(pill, `<span class="long">KiCad: no board open</span><span class="short">KiCad empty</span>`);
      pill.title = `Click to open ${name} in KiCad's PCB editor`;
    } else if (analysis && k.same_board === false) {
      pill.className = "pill warn clickable";
      setHtml(pill, `<span class="long">KiCad has another board · switch</span><span class="short">KiCad: other</span>`);
      pill.title = `KiCad shows ${k.open_board}, not ${name}. Click to switch KiCad to ${name}.`;
    } else {
      pill.className = "pill good clickable";
      setHtml(pill, `<span class="long">KiCad ${esc(k.version ?? "")} connected</span><span class="short">KiCad on</span>`);
      pill.title = `${k.open_board ?? ""}: click to bring it forward`;
    }
  } catch {
    pill.className = "pill muted";
    setHtml(pill, `<span class="long">KiCad: unknown</span><span class="short">KiCad ?</span>`);
    setKicadOff("It is not known whether KiCad has this board open: the advisor server does not answer.");
  }
}

function setKicadOff(why: string) {
  if (why === kicadOff) return;
  kicadOff = why;
  renderFindings();
}

// ---- open dialog ---------------------------------------------------------------------

async function openPath(path: string) {
  if (loading) return;
  loading = true;
  busy(true, "Reading and analysing the board…");
  try {
    await showBoard(await api.open(path));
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
  const bn = $("boardName");
  if (analysis) {
    const parts = analysis.board.path.split("/");
    bn.innerHTML = `<b>${esc(parts.pop()!)}</b> <span class="muted">${esc(parts.slice(-2).join("/"))}</span>`;
    bn.title = analysis.board.path;
  } else bn.textContent = "No board open";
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
  renderLoopStrip();
  loopScreen.render();
}

$("openBtn").addEventListener("click", () => showOpenDialog());
$("findings").addEventListener("click", () => changes.movedOn());
$("emptyOpen").addEventListener("click", () => showOpenDialog());
view.onCursor = (x, y) => ($("cursor").textContent = `${x.toFixed(2)}, ${y.toFixed(2)} mm`);

window.addEventListener("keydown", (e) => {
  if (shortcutsOff(e)) return;
  if (!$("batchView").hidden && e.key === "Escape") return showBatch(false);
  if (!analysis || setupFlow.active || loopScreen.active || !$("batchView").hidden) return;
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  const list = visibleFindings();
  const cur = current();
  if (cur && ["a", "x", "w", "b", "v", "r", "t", "s"].includes(e.key)) {
    e.preventDefault();
    if (e.repeat) return;
    if (e.key === "a" && cur.preview && (cur.preview.drc === "passed" || cur.decision === "accepted"))
      decideOn(cur.id, cur.decision === "accepted" ? "unaccept" : "accept");
    else if (e.key === "x") decideOn(selected!, "skip");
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
  const i = list.findIndex((f) => f.id === selected);
  if (e.key === "ArrowDown" || e.key === "j") {
    e.preventDefault();
    if (list.length) select(list[Math.min(list.length - 1, i + 1)].id, true);
  } else if (e.key === "ArrowUp" || e.key === "k") {
    e.preventDefault();
    if (list.length) select(list[Math.max(0, i - 1)].id, true);
  } else if (e.key === "Escape") {
    select(null);
  } else if (e.key === "l") {
    e.preventDefault();
    showLoops(true, cur?.check === "hot_loop" ? (cur.extra?.loop_id as string) : undefined);
  } else if (e.key === "f") {
    view.fit();
  } else if (e.key === "g" && !e.repeat) {
    pieces.toggle();
  }
});

$("kicadPill").addEventListener("click", () => kicadSwitch());
document.addEventListener("click", (e) => {
  if (!(e.target as HTMLElement).closest(".kicad-wrap")) $("kicadPop").hidden = true;
});
// back from KiCad: do not show what was known before you left
window.addEventListener("focus", () => {
  clearTimeout(pollTimer);
  pollTimer = window.setTimeout(poll, 0);
  void refreshKiCad();
});
renderAll();
poll();
void refreshKiCad();
setInterval(refreshKiCad, 10000);
