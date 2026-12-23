// Plane pieces (g): colour the ground and power pours of the active layer by what is joined there.
// A view, not a finding: it says what is joined and how it is tied, never whether that is good.
import { api, type LayerPieces, type PieceNet, type PiecesReply } from "./api";
import { setHtml } from "./live";
import { PIECE_COLORS } from "./copper";
import type { BoardView } from "./render";
import type { Analysis } from "./types";

export interface PiecesHost {
  view: BoardView;
  analysis: () => Analysis | null;
  esc: (s: string) => string;
  toast: (msg: string, kind?: "info" | "error") => void;
  /** The counts arrived, or the view was switched on or off. */
  onChange: () => void;
}

const count = (n: number, one: string) => `${n} ${n === 1 ? one : one + "s"}`;
const mm2 = (a: number) => `${a >= 100 ? a.toFixed(0) : a.toFixed(1)} mm²`;
/** 0.997 is "over 99%", not "100%": there is more than one piece. */
const pct = (s: number) => (s < 1 && s >= 0.995 ? "over 99%" : s < 0.01 ? "under 1%" : `${(s * 100).toFixed(0)}%`);

export class Pieces {
  on = false;
  private data: PiecesReply | null = null;
  private have = ""; // what ``data`` was asked for: the file version and which nets are ground or power
  private asking = "";
  private hovered = -1;

  constructor(private host: PiecesHost, private box: HTMLElement, private tip: HTMLElement) {
    const c = host.view.canvas;
    c.addEventListener("mousemove", (e) => this.hover(e));
    c.addEventListener("mouseleave", () => this.hover(null));
  }

  /** Get the counts for the board as shown, unless they are here already. Called after the page is drawn. */
  refresh(retry = false): void {
    const a = this.host.analysis();
    if (!a) return;
    const nets = Object.values(a.roles).filter((r) => r.role === "ground" || r.role === "power").map((r) => `${r.role[0]}${r.net}`);
    const want = [a.board.path, a.board.fingerprint.sha1, ...nets.sort()].join("\n");
    if (want === this.have || (want === this.asking && !retry)) return;
    this.asking = want;
    void api.planePieces().then(
      (d) => {
        if (this.asking !== want) return; // a newer question is on its way
        this.asking = "";
        if (d.sha1 !== this.host.view.rev) return; // saved meanwhile: asked again when that version is shown
        this.data = d;
        this.have = want;
        this.sync();
        this.host.onChange();
      },
      (e) => {
        // stays marked as asked, so a failure is not repeated on every redraw; g asks again
        if (this.asking === want && this.on) {
          this.host.toast(`Could not work out the plane pieces: ${(e as Error).message}`, "error");
          this.set(false);
        }
      },
    );
  }

  private get fresh(): PiecesReply | null {
    return this.data?.sha1 === this.host.view.rev ? this.data : null;
  }

  /** Colour the view as the current layer and data say. */
  sync(): void {
    const v = this.host.view;
    if (!v.active) this.on = false;
    const p = this.on ? (this.fresh?.layers[v.active!] ?? null) : null;
    if (p !== v.pieces) v.setPieces(p);
    this.hovered = -1;
    this.tip.hidden = true;
    this.render();
  }

  /** g: on or off, for the active layer. With none active, the one with the most ground copper becomes active. */
  toggle(layer?: string): void {
    const v = this.host.view;
    if (this.on && (!layer || layer === v.active)) return this.set(false);
    const pick = layer ?? v.active ?? this.mainLayer();
    if (!pick) return this.host.toast("This board has no ground or power pours to colour.");
    v.active = pick;
    v.visible.add(pick);
    v.showZones = true;
    this.set(true);
  }

  private set(on: boolean) {
    this.on = on;
    if (on) this.refresh(true);
    this.sync();
    this.host.view.draw();
    this.host.onChange();
  }

  private mainLayer(): string | null {
    const a = this.host.analysis();
    if (!a) return null;
    const rank = (l: string) => {
      const nets = Object.entries(a.planes[l]?.nets ?? {});
      const ground = nets.filter(([n]) => a.roles[n]?.role === "ground").reduce((s, [, f]) => s + f, 0);
      return ground * 1000 + nets.reduce((s, [, f]) => s + f, 0);
    };
    const best = [...a.board.copper_layers].sort((x, y) => rank(y) - rank(x))[0];
    return best && rank(best) > 0 ? best : null;
  }

  private name(net: string): string {
    return this.host.esc(this.host.analysis()?.roles[net]?.display ?? net.replace(/^\//, ""));
  }

  /** "22 pieces, largest 36%, 9 held by one tie or none" */
  private words(n: PieceNet): string {
    if (!n.filled) return "not filled";
    const small = n.smaller ? `${n.smaller} under ${this.data!.min_area} mm²` : "";
    if (!n.pieces) return `no piece of ${this.data!.min_area} mm² or more (${small})`;
    const how = n.pieces === 1 ? ["one piece", count(n.ties, "tie")] : [`${n.pieces} pieces`, `largest ${pct(n.largest)}`, n.weak ? `${n.weak} held by one tie or none` : ""];
    return [...how, small && `${small} not counted`].filter(Boolean).join(", ");
  }

  /** The lines of a layer in the board summary: its main nets only. */
  summary(layer: string): string {
    const d = this.fresh?.layers[layer];
    const share = this.host.analysis()?.planes[layer]?.nets ?? {};
    return (d?.nets ?? [])
      .filter((n) => !n.filled || (share[n.net] ?? 0) >= 0.1)
      .slice(0, 3)
      .map((n) => `<button class="pieceline" data-piece-line="${layer}" data-n="${this.host.esc(n.net)}" title="Show the pieces on the board (g)">${layer} ${this.name(n.net)}: ${this.words(n)}</button>`)
      .join("");
  }

  /** The key on the board while the view is on. */
  private render() {
    const v = this.host.view;
    this.box.hidden = !this.on;
    if (!this.on) return void setHtml(this.box, "");
    const d: LayerPieces | null = v.pieces;
    const close = `<button class="linkbtn" data-pieces-off title="Back to layer colours (g)">Close <kbd>g</kbd></button>`;
    let body: string;
    if (!d) body = `<span class="muted">Working out what is joined…</span>`;
    else if (!d.nets.length) body = `<span class="muted">No ground or power pour on this layer.</span>`;
    else {
      const rows = d.nets.slice(0, 2).map((n) => `<div><b>${this.name(n.net)}</b> ${this.words(n)}</div>`).join("");
      const more = d.nets.length > 2 ? `<div class="muted">and ${count(d.nets.length - 2, "smaller net")}; point at a piece to read it</div>` : "";
      const one = new Set(d.pieces.map((p) => p.net)).size < 2;
      const keys = (d.pieces.length > 1 ? d.pieces : [])
        .slice(0, one ? 4 : 3)
        .map((p) => `<span><i class="psw ${p.ties <= this.data!.weak_ties ? "weak" : ""}" style="background:${PIECE_COLORS[p.colour]}"></i>${one ? "" : this.name(p.net) + " "}${mm2(p.area)}, ${count(p.ties, "tie")}</span>`)
        .join("");
      const weak = d.pieces.some((p) => p.ties <= this.data!.weak_ties) ? `<span><i class="psw weak"></i>dashed: one tie or none</span>` : "";
      body = `${rows}${more}<div class="pkeys">${keys}${weak}</div>`;
    }
    if (setHtml(this.box, `<div class="phead"><b>${v.active} · what is joined on this layer</b>${close}</div>${body}`))
      this.box.querySelector("[data-pieces-off]")!.addEventListener("click", () => this.set(false));
  }

  private hover(e: MouseEvent | null) {
    const v = this.host.view;
    if (!this.on || !v.pieces) return;
    const i = e && !e.buttons && !v.marking && v.tool === "view" ? v.pieceAt(v.toBoard(e)) : -1;
    if (i !== this.hovered) {
      this.hovered = i;
      v.setPieceHover(i);
      this.tip.hidden = i < 0;
      if (i >= 0) this.tip.innerHTML = this.tipHtml(i);
    }
    if (i < 0) return;
    // beside the pointer, inside the board area
    const w = v.canvas.clientWidth, h = v.canvas.clientHeight;
    const r = v.canvas.getBoundingClientRect();
    const x = e!.clientX - r.left, y = e!.clientY - r.top;
    this.tip.style.left = `${Math.max(4, x + 16 + this.tip.offsetWidth > w ? x - 12 - this.tip.offsetWidth : x + 16)}px`;
    this.tip.style.top = `${Math.max(4, y + 14 + this.tip.offsetHeight > h ? y - 10 - this.tip.offsetHeight : y + 14)}px`;
  }

  private tipHtml(i: number): string {
    const d = this.host.view.pieces!;
    const p = d.pieces[i];
    const n = this.name(p.net);
    const net = d.nets.find((x) => x.net === p.net)!;
    const some = (xs: string[]) => (xs.length > 3 ? `${xs.slice(0, 3).join(", ")} and ${xs.length - 3} more` : xs.join(", "));
    const LINK: Record<string, string> = { "0R": "0 Ω", net_tie: "net tie", solder_bridge: "solder bridge" };
    const links = net.links.map((l) => `${this.host.esc(l.ref)} (${LINK[l.kind] ?? l.kind}) to ${l.nets.map((x) => this.name(x)).join(", ")}`);
    return `<div><b>${n}</b> · ${mm2(p.area)} · ${pct(p.share)} of ${n} on this layer</div>
      <div>${p.ties ? `${count(p.ties, "tie")} to ${n} on other layers` : `No tie to ${n} on other layers`}</div>
      ${p.through.length ? `<div class="muted">Parts of it are joined only through ${some(p.through.map((x) => this.host.esc(x)))}</div>` : ""}
      ${links.length ? `<div class="muted">${n} is joined by ${some(links)}</div>` : ""}`;
  }
}
