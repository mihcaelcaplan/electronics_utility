import { inUse, setHtml, shortcutsOff, takesText } from "./live";
import { BoardView, MARK_COLORS } from "./render";
import type { Analysis, ConnectorCand, Dielectric, Preset, SetupPatch } from "./types";

export type Step = "roles" | "stackup" | "outside";

export const ROLE_LABEL: Record<string, string> = {
  switch_node: "switch node",
  gate_drive: "gate drive",
  clock: "clock",
  rf: "RF",
  fast_digital: "fast digital",
  slow_digital: "slow digital",
  analog: "analog / sensitive",
  power: "power",
  ground: "ground",
  other: "other",
};
const ROLE_ORDER = ["switch_node", "gate_drive", "clock", "rf", "fast_digital", "analog", "slow_digital", "power", "ground", "other"];
/** keys that assign roles, in ROLE_ORDER: the home row, and e for the one added later */
const ROLE_KEYS = ["a", "e", "s", "d", "f", "g", "h", "j", "k", "l"];
const EDGE_ROLES: [string, number][] = [
  ["switch_node", 5],
  ["gate_drive", 10],
  ["clock", 2],
  ["rf", 0.5],
  ["fast_digital", 3],
  ["slow_digital", 50],
];
const KIND_LABEL: Record<string, string> = { cable: "Cable", board_to_board: "Board-to-board", none: "No cable" };
const KINDS = ["cable", "board_to_board", "none"];

function esc(s: string): string {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);
}

function shortNet(n: string): string {
  const m = n.replace(/\{slash\}/g, "/").match(/^Net-\((.+)\)$/);
  if (m) {
    const parts = m[1].split("-");
    return parts.length > 1 ? `${parts[0]}.${parts.slice(1).join("-")}` : m[1];
  }
  return n.replace(/^\//, "");
}

interface Deps {
  analysis: () => Analysis | null;
  save: (patch: SetupPatch) => Promise<boolean>;
  close: () => void;
  highlightNets: (nets: string[]) => void;
}

export class SetupFlow {
  step: Step = "roles";
  active = false;
  private pendingRoles: Record<string, string> = {};
  private pendingConn: Record<string, string> = {};
  private pendingEnclosure: string | null = null;
  private pendingEdge: Record<string, number | null> = {};
  private stackChoice: { source: string; preset?: string; dielectrics?: Dielectric[] } | null = null;
  private filter: "review" | "all" = "review";
  private focusNet: string | null = null;
  private order: string[] = []; // nets in the order the table shows them
  private search = "";
  private saving = false;

  constructor(private el: HTMLElement, private view: BoardView, private deps: Deps) {
    view.onMark = (ref) => {
      this.pendingConn[ref] = view.markTool;
      this.syncMarkers();
      if (this.step === "outside") this.render();
    };
    window.addEventListener("keydown", (e) => this.rolesKey(e), true);
    window.addEventListener("keydown", (e) => {
      if (!this.active || shortcutsOff(e) || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "Escape" && !this.view.marking) return e.stopPropagation(), this.close(); // answers not saved yet are kept
      if (this.step !== "outside") return;
      const k = { "1": "cable", "2": "board_to_board", "3": "none" }[e.key];
      if (k) {
        e.preventDefault();
        e.stopPropagation();
        this.view.markTool = k;
        if (!this.view.marking) this.view.setMarking(true);
        this.render();
        this.view.draw();
      } else if (e.key === "m") {
        this.view.setMarking(!this.view.marking);
        this.render();
      } else if (e.key === "Escape" && this.view.marking) {
        e.stopPropagation();
        this.view.setMarking(false);
        this.render();
      }
    }, true);
  }

  /** Arrow keys step through rows; ROLE_KEYS assign a role, Enter keeps the guess; both advance. */
  private rolesKey(e: KeyboardEvent) {
    if (!this.active || this.step !== "roles") return;
    if (shortcutsOff(e) && !((e.metaKey || e.ctrlKey) && takesText(e.target as Element))) return;
    const on = (e.target as HTMLElement).closest("button, a, summary");
    if (e.key === "Enter" && on && !on.matches(".netname")) return; // Enter presses the focused button
    const a = this.deps.analysis();
    if (!a) return;
    if ((e.metaKey || e.ctrlKey) && e.key === "s") {
      e.preventDefault();
      if (Object.keys(this.pendingRoles).length) this.saveRoles();
      return;
    }
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const i = this.focusNet ? this.order.indexOf(this.focusNet) : -1;
    const move = (to: number) => {
      if (!this.order.length) return;
      this.focusNet = this.order[Math.max(0, Math.min(this.order.length - 1, to))];
      this.deps.highlightNets([this.focusNet]);
      this.render();
    };
    const k = e.key.toLowerCase();
    if (e.key === "ArrowDown") {
      e.preventDefault();
      move(i + 1);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      move(i < 0 ? 0 : i - 1);
    } else if (ROLE_KEYS.includes(k) && this.focusNet) {
      e.preventDefault();
      this.pendingRoles[this.focusNet] = ROLE_ORDER[ROLE_KEYS.indexOf(k)];
      move(i + 1);
    } else if (e.key === "Enter" && this.focusNet) {
      e.preventDefault();
      this.pendingRoles[this.focusNet] = this.pendingRoles[this.focusNet] ?? a.roles[this.focusNet].role;
      move(i + 1);
    } else if ((e.key === "Backspace" || e.key === "Delete") && this.focusNet) {
      e.preventDefault();
      delete this.pendingRoles[this.focusNet];
      this.render();
    }
  }

  private saveRoles() {
    this.commit({ roles: { ...this.pendingRoles }, confirm: ["roles"] }, () => (this.pendingRoles = {}));
  }

  get dirty(): boolean {
    return (
      Object.keys(this.pendingRoles).length > 0 ||
      Object.keys(this.pendingConn).length > 0 ||
      this.pendingEnclosure !== null ||
      Object.keys(this.pendingEdge).length > 0
    );
  }

  /** Is there an answer in this step that is not saved? */
  unsaved(step: Step): boolean {
    if (step === "roles") return Object.keys(this.pendingRoles).length > 0;
    if (step === "stackup") return false;
    return Object.keys(this.pendingConn).length > 0 || this.pendingEnclosure !== null || Object.keys(this.pendingEdge).length > 0;
  }

  /** Another board: answers not saved belong to the old one. */
  forget() {
    this.pendingRoles = {};
    this.pendingConn = {};
    this.pendingEnclosure = null;
    this.pendingEdge = {};
    this.stackChoice = null;
    this.focusNet = null;
    this.search = "";
  }

  /** ``net``: the one to say the role of. */
  open(step: Step, net = "") {
    this.active = true;
    this.step = step;
    if (net) {
      this.focusNet = net;
      this.search = "";
      this.filter = this.deps.analysis()?.roles[net]?.confirmed ? "all" : "review";
      this.deps.highlightNets([net]);
    }
    this.stackChoice = null;
    this.syncMarkers();
    this.render();
  }

  close() {
    this.active = false;
    this.view.setMarking(false);
    this.view.showMarkers = false;
    this.view.draw();
    this.deps.close();
  }

  /** Re-render after new analysis arrives. */
  refresh() {
    if (!this.active) return;
    this.syncMarkers();
    if (!inUse(this.el, () => this.refresh())) this.render();
  }

  private syncMarkers() {
    const a = this.deps.analysis();
    this.view.markers = (a?.setup.connectors ?? []).map((c) => ({
      ref: c.ref,
      kind: this.pendingConn[c.ref] ?? c.kind,
      confirmed: c.confirmed || c.ref in this.pendingConn,
      pads: c.pads,
    }));
    this.view.showMarkers = this.active && this.step === "outside";
    this.view.draw();
  }

  private async commit(patch: SetupPatch, clear: () => void) {
    if (this.saving) return;
    this.saving = true;
    this.render();
    const ok = await this.deps.save(patch);
    this.saving = false;
    if (ok) clear();
    this.refresh();
  }

  render() {
    const a = this.deps.analysis();
    if (!a || !this.active) return;
    const p = a.setup.progress;
    const tab = (s: Step, label: string, badge: string, done: boolean) =>
      `<button class="steptab ${this.step === s ? "on" : ""}" data-step="${s}"><span class="dot ${done ? "good" : "warn"}"></span>${label}<span class="muted small">${badge}</span></button>`;
    const outsideLeft = p.connectors_left + (p.enclosure_needed ? 1 : 0);
    const html = `
      <div class="setup-top">
        <button class="linkbtn" id="setupBack">‹ Findings</button>
        <span class="muted small" title="${esc(a.setup.sidecar)}">Saved next to the board in ${esc(a.setup.sidecar.split("/").pop()!)}</span>
      </div>
      <div class="steptabs">
        ${tab("roles", "1 Net roles", p.roles_left ? `${p.roles_left} to review` : "done", !p.roles_left)}
        ${tab("stackup", "2 Stackup", p.stackup_needed ? "confirm" : "confirmed", !p.stackup_needed)}
        ${tab("outside", "3 Outside world", outsideLeft ? `${outsideLeft} to answer` : "done", !outsideLeft)}
      </div>
      <div class="stepbody">${this.step === "roles" ? this.rolesHtml(a) : this.step === "stackup" ? this.stackupHtml(a) : this.outsideHtml(a)}</div>`;
    if (!setHtml(this.el, html)) return;
    this.el.querySelector("#setupBack")!.addEventListener("click", () => this.close());
    this.el.querySelectorAll<HTMLButtonElement>(".steptab").forEach((b) =>
      b.addEventListener("click", () => {
        this.step = b.dataset.step as Step;
        if (this.step !== "outside") this.view.setMarking(false);
        this.syncMarkers();
        this.render();
      }),
    );
    if (this.step === "roles") this.bindRoles(a);
    else if (this.step === "stackup") this.bindStackup(a);
    else this.bindOutside(a);
  }

  // ---- step 1: net roles ------------------------------------------------------------

  private rolesHtml(a: Analysis): string {
    // "To review" keeps rows you have just answered visible (they are not saved yet),
    // and rows stay in the group of their guess so they do not jump while you work.
    const rows = Object.values(a.roles)
      .filter((r) => !r.net.startsWith("unconnected"))
      .filter((r) => this.filter === "all" || !r.confirmed)
      .filter((r) => !this.search || (r.net + " " + r.display).toLowerCase().includes(this.search.toLowerCase()))
      .map((r) => {
        const guess = a.setup.guesses[r.net]?.role ?? r.role;
        const role = this.pendingRoles[r.net] ?? r.role;
        const answered = r.net in this.pendingRoles || r.confirmed;
        return { r, role, guess, answered, changed: answered && role !== guess, pending: r.net in this.pendingRoles };
      });
    const groups = ROLE_ORDER.map((role) => ({ role, rows: rows.filter((x) => x.r.role === role).sort((x, y) => x.r.confidence - y.r.confidence) })).filter(
      (g) => g.rows.length,
    );
    this.order = groups.flatMap((g) => g.rows.map((x) => x.r.net));
    if (this.focusNet && !this.order.includes(this.focusNet)) this.focusNet = null;
    const opts = (cur: string) =>
      ROLE_ORDER.map((o, i) => `<option value="${o}" ${o === cur ? "selected" : ""}>${ROLE_KEYS[i]} · ${ROLE_LABEL[o]}</option>`).join("");
    const pending = Object.keys(this.pendingRoles).length;
    const keys = ROLE_ORDER.map((o, i) => `<span><kbd>${ROLE_KEYS[i]}</kbd>${ROLE_LABEL[o]}</span>`).join("");
    const body = groups.length
      ? groups
          .map(
            (g) => `<div class="rgroup">
          <div class="rghead"><b>${ROLE_LABEL[g.role]}</b><span class="muted small">${g.rows.length}</span>
            ${g.rows.some((x) => !x.answered) ? `<button class="btn tiny" data-confirm-group="${g.role}">Keep all ${g.rows.filter((x) => !x.answered).length} guesses</button>` : ""}</div>
          ${g.rows
            .map(
              (x) => {
              const refused = x.pending ? undefined : a.setup.refused[x.r.net];
              return `<div class="rrow ${x.answered ? "done" : ""} ${x.changed ? "changed" : ""} ${x.pending ? "pending" : ""} ${x.r.net === this.focusNet ? "focus" : ""}" data-row="${esc(x.r.net)}">
              <span class="tick">${x.changed ? "●" : x.answered ? "✓" : ""}</span>
              <button class="netname" data-net="${esc(x.r.net)}" title="${esc(x.r.net)}">${esc(x.r.display || shortNet(x.r.net))}</button>
              <select data-role-net="${esc(x.r.net)}">${opts(x.role)}</select>
              <span class="conf ${x.r.confidence < 0.6 ? "low" : ""}">${x.r.source === "user" ? "you" : Math.round(x.r.confidence * 100) + "%"}</span>
              <div class="why muted small">${x.changed ? `guess was ${esc(ROLE_LABEL[x.guess])} · ` : ""}${esc(refused ? (a.setup.guesses[x.r.net]?.reason ?? "") : x.r.reason)}${x.r.io_connectors.length ? ` · reaches ${esc(x.r.io_connectors.join(", "))}` : ""}</div>
              ${x.r.net === this.focusNet && !x.answered ? `<div class="keep"><button class="btn tiny" data-keep="${esc(x.r.net)}">Yes, ${esc(ROLE_LABEL[x.role as keyof typeof ROLE_LABEL])}</button></div>` : ""}
              ${refused ? `<div class="refused small">You said ${esc(ROLE_LABEL[refused.role as keyof typeof ROLE_LABEL] ?? refused.role)}, which is not used: ${esc(refused.why)}.</div>` : ""}
            </div>`;
              },
            )
            .join("")}
        </div>`,
          )
          .join("")
      : `<p class="muted">${this.filter === "review" ? (this.search ? "No net to review matches the filter." : "Every net is confirmed. Switch to All to change one.") : "No nets match."}</p>`;
    return `
      <div class="keyhelp small"><span><kbd>↑</kbd><kbd>↓</kbd>step</span>${keys}<span><kbd>⏎</kbd>keep guess</span><span><kbd>⌫</kbd>undo</span><span><kbd>⌘S</kbd>save</span></div>
      <div class="row filters">
        <button class="seg ${this.filter === "review" ? "on" : ""}" data-filter="review">To review (${a.setup.progress.roles_left})</button>
        <button class="seg ${this.filter === "all" ? "on" : ""}" data-filter="all">All</button>
        <input type="search" id="netSearch" placeholder="Filter nets" value="${esc(this.search)}" />
      </div>
      <div class="rlist">${body}</div>
      ${a.setup.orphans.length ? `<p class="muted small">${a.setup.orphans.length} saved role(s) refer to nets no longer on the board.</p>` : ""}
      <div class="savebar">
        <span class="muted small">${pending ? `${pending} answer(s) not saved` : "Press ↓ to start. Answers are saved to the project, never to the board."}</span>
        ${pending ? `<button class="btn" id="discard">Discard</button>` : ""}
        <button class="btn primary" id="saveRoles" ${pending && !this.saving ? "" : "disabled"}>${this.saving ? "Saving…" : "Save and re-rank"}</button>
      </div>`;
  }

  private bindRoles(a: Analysis) {
    const el = this.el;
    el.querySelectorAll<HTMLButtonElement>("[data-filter]").forEach((b) =>
      b.addEventListener("click", () => {
        this.filter = b.dataset.filter as "review" | "all";
        this.render();
      }),
    );
    const search = el.querySelector<HTMLInputElement>("#netSearch")!;
    search.addEventListener("input", () => {
      this.search = search.value;
      this.render();
    });
    el.querySelectorAll<HTMLSelectElement>("[data-role-net]").forEach((s) =>
      s.addEventListener("change", () => {
        this.pendingRoles[s.dataset.roleNet!] = s.value;
        this.render();
      }),
    );
    el.querySelectorAll<HTMLButtonElement>("[data-confirm-group]").forEach((b) =>
      b.addEventListener("click", () => {
        for (const r of Object.values(a.roles)) {
          if (r.role === b.dataset.confirmGroup && !r.confirmed && !(r.net in this.pendingRoles) && !r.net.startsWith("unconnected"))
            this.pendingRoles[r.net] = r.role;
        }
        this.render();
      }),
    );
    el.querySelector<HTMLButtonElement>("[data-keep]")?.addEventListener("click", (e) => {
      const n = (e.currentTarget as HTMLElement).dataset.keep!;
      this.pendingRoles[n] = a.roles[n].role;
      this.render();
    });
    el.querySelectorAll<HTMLButtonElement>(".netname").forEach((b) =>
      b.addEventListener("click", () => {
        this.focusNet = b.dataset.net!;
        this.deps.highlightNets([this.focusNet]);
        this.render();
      }),
    );
    el.querySelectorAll<HTMLSelectElement>("[data-role-net]").forEach((sel) => sel.addEventListener("change", () => sel.blur()));
    el.querySelector(".rrow.focus")?.scrollIntoView({ block: "nearest" });
    el.querySelector("#discard")?.addEventListener("click", () => {
      this.pendingRoles = {};
      this.render();
    });
    el.querySelector("#saveRoles")?.addEventListener("click", () => this.saveRoles());
  }

  // ---- step 2: stackup ----------------------------------------------------------------

  private currentChoice(a: Analysis) {
    if (this.stackChoice) return this.stackChoice;
    const saved = a.setup.stackup_choice;
    if (saved?.source) return saved as { source: string; preset?: string; dielectrics?: Dielectric[] };
    if (a.stackup.suggested_preset) return { source: "preset", preset: a.stackup.suggested_preset };
    return { source: a.stackup.board_status === "placeholder" || a.stackup.board_status === "missing" ? "preset" : "board" };
  }

  private choiceDielectrics(a: Analysis, c: { source: string; preset?: string; dielectrics?: Dielectric[] }): Dielectric[] {
    if (c.source === "preset") return a.setup.presets.find((p) => p.id === c.preset)?.dielectrics ?? [];
    if (c.source === "custom") return c.dielectrics ?? this.boardDielectrics(a);
    return this.boardDielectrics(a);
  }

  private boardDielectrics(a: Analysis): Dielectric[] {
    const n = a.board.copper_layers.length - 1;
    const d = a.stackup.board_dielectrics;
    if (d.length === n) return d;
    return Array.from({ length: n }, (_, i) => ({ type: i % 2 ? "core" : "prepreg", thickness: null, material: "FR4", epsilon_r: 4.5 }));
  }

  private stackupHtml(a: Analysis): string {
    const c = this.currentChoice(a);
    const cu = a.board.copper_layers;
    const diel = this.choiceDielectrics(a, c);
    const heights = cu
      .filter((_l, i) => i === 0 || i === cu.length - 1)
      .map((l) => {
        const i = cu.indexOf(l);
        const d = diel[i === 0 ? 0 : i - 1];
        return `${l} → ${i === 0 ? cu[1] : cu[i - 1]}: <b>${d?.thickness != null ? d.thickness.toFixed(3) + " mm" : "?"}</b>`;
      })
      .join(" · ");
    const warn =
      a.stackup.board_status === "placeholder" || a.stackup.board_status === "missing"
        ? `<div class="banner bad">The board still has KiCad's ${a.stackup.board_status === "missing" ? "missing" : "placeholder"} stackup. Until you pick the real one, distances to the reference plane are guesses and the height-based measures are withheld.</div>`
        : a.stackup.board_status === "default_material"
          ? `<div class="banner warn">The board's thicknesses are set, but Er, loss and material are KiCad defaults.</div>`
          : "";
    const presetCard = (p: Preset) => {
      const on = c.source === "preset" && c.preset === p.id;
      const th = p.dielectrics.map((d) => `${d.thickness?.toFixed(3)}`).join(" / ");
      const er = p.dielectrics.map((d) => (d.epsilon_r ?? "?").toString()).join(" / ");
      return `<label class="choice ${on ? "on" : ""}">
        <input type="radio" name="stk" value="preset:${p.id}" ${on ? "checked" : ""}/>
        <div><b>${esc(p.name)}</b> ${a.stackup.suggested_preset === p.id ? '<span class="tag good">matches your board</span>' : ""}
          <div class="muted small">Dielectrics ${th} mm · Er ${er}</div>
          <div class="muted small">${p.notes.map(esc).join(" ")} Read from <a href="${esc(p.source)}" target="_blank" rel="noreferrer">${esc(p.fab)}</a> on ${p.read_on}.</div>
        </div></label>`;
    };
    const boardD = this.boardDielectrics(a);
    const custom = c.source === "custom" ? c.dielectrics ?? boardD : boardD;
    const customRows = custom
      .map(
        (d, i) => `<tr><td>${cu[i]} – ${cu[i + 1]}</td>
        <td><input type="number" step="0.001" min="0.02" data-cth="${i}" value="${d.thickness ?? ""}"/> mm</td>
        <td><input type="number" step="0.01" min="1" data-cer="${i}" value="${d.epsilon_r ?? ""}"/></td></tr>`,
      )
      .join("");
    const boardSummary = boardD.map((d) => (d.thickness != null ? d.thickness.toFixed(3) : "?")).join(" / ");
    return `
      ${warn}
      <p class="muted small">The stackup sets the height from each signal layer to its reference plane, which scales the return-path and edge measures. Presets use only numbers the fab publishes.</p>
      <div class="choices">
        ${a.setup.presets.map(presetCard).join("") || `<p class="muted">No presets for ${cu.length}-layer boards yet.</p>`}
        <label class="choice ${c.source === "board" ? "on" : ""}">
          <input type="radio" name="stk" value="board" ${c.source === "board" ? "checked" : ""}/>
          <div><b>The stackup in the board file is the real one</b><div class="muted small">Dielectrics ${boardSummary} mm</div></div>
        </label>
        <label class="choice ${c.source === "custom" ? "on" : ""}">
          <input type="radio" name="stk" value="custom" ${c.source === "custom" ? "checked" : ""}/>
          <div><b>Enter it</b>
            ${c.source === "custom" ? `<table class="ctable"><tr><th>Between</th><th>Thickness</th><th>Er</th></tr>${customRows}</table>` : ""}
          </div>
        </label>
      </div>
      <div class="heights muted small">Height to the next layer: ${heights}</div>
      <div class="savebar">
        <span class="muted small">${a.setup.confirmed.stackup ? "Confirmed. You can change it at any time." : "Not confirmed yet."}</span>
        <button class="btn primary" id="saveStack" ${this.saving ? "disabled" : ""}>${this.saving ? "Saving…" : "Confirm stackup"}</button>
      </div>`;
  }

  private bindStackup(a: Analysis) {
    this.el.querySelectorAll<HTMLInputElement>('input[name="stk"]').forEach((r) =>
      r.addEventListener("change", () => {
        const v = r.value;
        if (v.startsWith("preset:")) this.stackChoice = { source: "preset", preset: v.slice(7) };
        else if (v === "custom") this.stackChoice = { source: "custom", dielectrics: this.boardDielectrics(a).map((d) => ({ ...d })) };
        else this.stackChoice = { source: "board" };
        this.render();
      }),
    );
    const readCustom = () => {
      const c = this.currentChoice(a);
      if (c.source !== "custom") return;
      const d = (c.dielectrics ?? this.boardDielectrics(a)).map((x) => ({ ...x }));
      this.el.querySelectorAll<HTMLInputElement>("[data-cth]").forEach((i) => (d[+i.dataset.cth!].thickness = i.value ? +i.value : null));
      this.el.querySelectorAll<HTMLInputElement>("[data-cer]").forEach((i) => (d[+i.dataset.cer!].epsilon_r = i.value ? +i.value : null));
      this.stackChoice = { source: "custom", dielectrics: d };
    };
    this.el.querySelectorAll<HTMLInputElement>("[data-cth],[data-cer]").forEach((i) => i.addEventListener("change", () => {
      readCustom();
      setTimeout(() => this.render()); // once Tab has moved on: the field it goes to must still be there
    }));
    this.el.querySelector("#saveStack")!.addEventListener("click", () => {
      readCustom();
      const c = this.currentChoice(a);
      if (c.source === "custom" && (c.dielectrics ?? []).some((d) => !d.thickness)) {
        alert("Enter a thickness for every dielectric.");
        return;
      }
      this.commit({ stackup: c, confirm: ["stackup"] }, () => (this.stackChoice = null));
    });
  }

  // ---- step 3: outside world ---------------------------------------------------------------

  private outsideHtml(a: Analysis): string {
    const tool = this.view.markTool;
    const marking = this.view.marking;
    const legend = KINDS.map(
      (k, i) =>
        `<button class="mk ${marking && tool === k ? "on" : ""}" data-tool="${k}"><kbd>${i + 1}</kbd><i style="background:${MARK_COLORS[k]}"></i>${KIND_LABEL[k]}</button>`,
    ).join("");
    const rows = a.setup.connectors
      .map((c: ConnectorCand) => {
        const kind = this.pendingConn[c.ref] ?? c.kind;
        const done = c.confirmed || c.ref in this.pendingConn;
        return `<div class="crow ${done ? "done" : ""}">
          <span class="tick">${done ? "✓" : ""}</span>
          <div class="cname"><b>${esc(c.ref)}</b> <span class="muted small">${esc(c.value)}</span>
            <div class="muted small">${done ? "" : `guess: ${esc(c.why)} · `}${esc(c.nets.slice(0, 4).map(shortNet).join(", "))}${c.nets.length > 4 ? "…" : ""}</div></div>
          <div class="segs">${KINDS.map(
            (k) => `<button class="seg ${kind === k ? "on" : ""} ${kind === k && !done ? "guess" : ""}" data-ref="${esc(c.ref)}" data-kind="${k}" style="${kind === k ? `--c:${MARK_COLORS[k]}` : ""}">${KIND_LABEL[k]}</button>`,
          ).join("")}</div>
        </div>`;
      })
      .join("");
    const enc = this.pendingEnclosure ?? a.setup.enclosure;
    const encOpt = (v: string, label: string) =>
      `<label class="radio"><input type="radio" name="enc" value="${v}" ${enc === v ? "checked" : ""}/> ${label}</label>`;
    const edge = EDGE_ROLES.map(([role, def]) => {
      const v = role in this.pendingEdge ? this.pendingEdge[role] : a.setup.edge_ns[role];
      return `<label class="edge"><span>${ROLE_LABEL[role]}</span><input type="number" min="0.05" step="0.1" data-edge="${role}" placeholder="${def}" value="${v ?? ""}"/> ns</label>`;
    }).join("");
    const dirty = this.dirty && (Object.keys(this.pendingConn).length || this.pendingEnclosure !== null || Object.keys(this.pendingEdge).length);
    return `
      <p class="muted small">Cables are usually what actually radiates. Mark which connectors have one plugged in: this decides which nets count as I/O and how the connector checks rank.</p>
      <div class="marker-tools">
        <button class="btn ${marking ? "primary" : ""}" id="markToggle">${marking ? "Marking on board (M)" : "Mark on board (M)"}</button>
        <div class="mks">${legend}</div>
      </div>
      <p class="muted small">${marking ? "Click near a hole to mark its connector; the pointer snaps to the nearest candidate. Keys 1-3 switch type, Esc stops." : "Or set each one below. Dashed outlines on the board are guesses."}</p>
      <div class="clist">${rows || '<p class="muted">No connector or through-hole candidates on this board.</p>'}</div>
      <h4>Enclosure</h4>
      <div class="encs">${encOpt("none", "None or plastic")}${encOpt("metal", "Metal")}${encOpt("unknown", "Not decided")}</div>
      <h4>How fast the fast things switch <span class="muted small">10–90% edge time, blank uses the default</span></h4>
      <div class="edges">${edge}</div>
      <div class="savebar">
        <span class="muted small">${dirty ? "Changes not saved" : a.setup.confirmed.outside ? "Confirmed." : "Saving confirms every connector as shown."}</span>
        <button class="btn primary" id="saveOutside" ${this.saving ? "disabled" : ""}>${this.saving ? "Saving…" : "Confirm outside world"}</button>
      </div>`;
  }

  private bindOutside(a: Analysis) {
    const el = this.el;
    el.querySelector("#markToggle")!.addEventListener("click", () => {
      this.view.setMarking(!this.view.marking);
      this.render();
    });
    el.querySelectorAll<HTMLButtonElement>("[data-tool]").forEach((b) =>
      b.addEventListener("click", () => {
        this.view.markTool = b.dataset.tool!;
        this.view.setMarking(true);
        this.render();
      }),
    );
    el.querySelectorAll<HTMLButtonElement>("[data-ref]").forEach((b) =>
      b.addEventListener("click", () => {
        this.pendingConn[b.dataset.ref!] = b.dataset.kind!;
        this.syncMarkers();
        this.render();
      }),
    );
    el.querySelectorAll<HTMLInputElement>('input[name="enc"]').forEach((r) =>
      r.addEventListener("change", () => {
        this.pendingEnclosure = r.value;
        this.render();
      }),
    );
    el.querySelectorAll<HTMLInputElement>("[data-edge]").forEach((i) =>
      i.addEventListener("change", () => {
        this.pendingEdge[i.dataset.edge!] = i.value ? +i.value : null;
      }),
    );
    el.querySelector("#saveOutside")!.addEventListener("click", () => {
      const connectors: Record<string, string> = {};
      for (const c of a.setup.connectors) connectors[c.ref] = this.pendingConn[c.ref] ?? c.kind;
      const patch: SetupPatch = { connectors, confirm: ["outside"] };
      const enc = this.pendingEnclosure ?? a.setup.enclosure;
      if (enc) patch.enclosure = enc;
      if (Object.keys(this.pendingEdge).length) patch.edge_ns = { ...this.pendingEdge };
      this.view.setMarking(false);
      this.commit(patch, () => {
        this.pendingConn = {};
        this.pendingEnclosure = null;
        this.pendingEdge = {};
      });
    });
  }
}
