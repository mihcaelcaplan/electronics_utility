// The few open questions (questions.py picks them, three at most). The one about a loop is shown on that
// loop's finding; the others stand above the findings. Nothing here blocks: a question can be left alone.
import type { Finding, OpenQuestion, Questions } from "./types";

interface Host {
  esc: (s: string) => string;
  questions: () => Questions | null;
  /** Is this finding's card on the page? */
  shown: (id: string) => boolean;
  busy: () => boolean;
  /** The file on disk is newer than the analysis. */
  stale: () => boolean;
}

/** What a fix that is held waits for, as the checks put it. */
interface Waits { kind: "net" | "loop" | "grounds" | "load"; nets?: string[]; ref?: string; loop?: string }

const SETTLES: Record<Waits["kind"], string[]> = { net: ["roles", "ground"], loop: ["loop"], grounds: ["grounds", "isolation"], load: ["load"] };

/** The warning a question stands in for: what holds until it is answered. Shown with the question, open or closed. */
const UNTIL: Record<string, string> = {
  isolation: "Add no copper, via or capacitor across this gap until you have answered. Automatic fixes near it are withheld.",
  stackup: "Until you have answered, height-based measures are withheld.",
};

export class QuestionBlock {
  openAnswers = false;
  opened = ""; // the question whose choices are shown
  changing = ""; // the answered question whose choices are open
  refused: { id: string; text: string } | null = null; // the last answer was not taken over, and why
  constructor(private host: Host) {}

  private get q(): Questions | null { return this.host.questions(); }

  /** The questions that stand above the findings now. A warning or a guess about the same thing is not shown beside them. */
  above(): OpenQuestion[] {
    return this.q && this.q.state !== "idle" ? this.q.open.filter((q) => !this.onCard(q)) : [];
  }

  /** Does this problem carry a question? */
  on = (f: Finding) => !!this.q?.open.some((q) => this.onCard(q) === f.id);

  /** The question that belongs on this finding's own card. */
  private onCard(q: OpenQuestion): string | null {
    return q.kind === "loop" ? (q.waiting.find((id) => this.host.shown(id)) ?? null) : null;
  }

  /** Choices of an open question, or of an answered one that is being changed. ``more``: a further way to answer. */
  private choices(id: string, answers: { id: string; label: string }[], off: boolean, now = "", more = ""): string {
    const { esc } = this.host;
    const one = (a: { id: string; label: string }) => `<button class="btn sm" data-answer="${esc(a.id)}" data-q="${id}" ${off || a.id === now ? "disabled" : ""} ${a.id === now ? 'aria-pressed="true"' : ""}>${esc(a.label)}</button>`;
    const no = this.refused?.id === id ? `<div class="qrefused small" role="alert">${esc(this.refused.text)}</div>` : "";
    return `${no}<div class="qacts" role="group">${answers.filter((a) => a.id !== "unsure").map(one).join("")}${more}${answers.filter((a) => a.id === "unsure").map(one).join("")}</div>`;
  }

  private open(q: OpenQuestion): string {
    const { esc } = this.host, off = this.host.busy() || !this.q!.current || !q.current;
    const path = q.kind === "loop" ? `<button class="btn sm" data-qloop="${q.id}">Correct the path…</button>` : "";
    return `${this.choices(q.id, q.answers, off, "", path)}<div class="small muted">${esc(q.why)}${q.nets.length && q.kind !== "loop" ? ` <button class="linkbtn" data-qshow="${q.id}">Show on the board</button>` : ""}</div>`;
  }

  /** One line each, and one at a time with its choices, so that the findings stay in sight. */
  private row(q: OpenQuestion, on: boolean): string {
    const { esc } = this.host;
    return `<li class="qrow" id="q-${q.id}"><button class="qtext" data-qopen="${q.id}" aria-expanded="${on}">${esc(q.text)}</button>${UNTIL[q.kind] ? `<div class="quntil small">${UNTIL[q.kind]}</div>` : ""}
      ${on ? this.open(q) + (q.evidence.length ? `<details class="small"><summary class="muted">What the board shows</summary><ul class="assume">${q.evidence.map((e) => `<li>${esc(e)}</li>`).join("")}</ul></details>` : "") : ""}</li>`;
  }

  /** The part of a finding's card that asks: under its title, open or closed. The title is the question. */
  card(f: Finding): string {
    const q = this.q?.open.find((x) => this.onCard(x) === f.id);
    return q ? `<div class="qcard" id="q-${q.id}">${q.text === f.title ? "" : `<div class="qtext">${this.host.esc(q.text)}</div>`}${this.open(q)}</div>` : "";
  }

  /** The question a held fix waits for, if it is open now. */
  private asked(f: Finding, row: Finding): OpenQuestion | undefined {
    const w = f.extra?.fix_waits_for as Waits | undefined;
    return w && this.q?.open.find((q) => SETTLES[w.kind]?.includes(q.kind) && q.waiting.includes(row.id) && (w.kind !== "net" || q.nets.some((n) => w.nets?.includes(n))));
  }

  held = (f: Finding) => !!f.extra?.fix_waits_for;

  /** In place of a fix: what it waits for, and the way there. No button that changes anything. */
  waits(f: Finding, row: Finding): string {
    const { esc } = this.host, Q = this.q, w = f.extra!.fix_waits_for as Waits;
    const q = this.asked(f, row);
    const unsure = Q?.answered.find((e) => e.answer === "unsure" && SETTLES[w.kind]?.includes(e.kind) && (w.kind === "load" ? e.refs.includes(w.ref!) : w.kind === "loop" ? f.nets.some((n) => e.nets.includes(n)) : !!w.nets?.some((n) => e.nets.includes(n))));
    const part = f.check === "return_gap" && w.kind === "grounds"; // the void can be closed whatever you answer
    const way = q
      ? `${part ? "The rest waits for" : "It waits for"}: “${esc(q.text)}” <button class="linkbtn" data-goto="${q.id}">Go to the question</button>`
      : unsure
        ? `You answered “Not sure” to: “${esc(unsure.text)}” <button class="linkbtn" data-goto="answers">Change that</button>`
        : w.kind === "loop"
          ? `<button class="linkbtn" data-act="loop">Check the loop</button>`
          : w.kind === "net"
            ? `<button class="linkbtn" data-act="roles">Say what it is in Setup</button>`
            : Q?.state === "looking"
              ? "Its question is still being worked out."
              : "Its question is not among those open now: three at most are asked at a time.";
    return `<div class="fix waits"><span class="label">${part ? "What to do so far" : "No fix yet"}</span>${esc(f.fix)}<div class="qway">${way}</div></div>`;
  }

  /** The block above the findings. */
  html(): string {
    const { esc } = this.host, Q = this.q;
    if (!Q || Q.state === "idle") return "";
    const rows = this.above(), n = Q.open.length;
    const off = this.host.busy() || !Q.current, unsure = Q.answered.filter((e) => e.answer === "unsure").length;
    const say = Q.effect ? Q.answered.find((e) => e.id === Q.effect!.id) : undefined;
    const last = Q.effect
      ? `<div class="qeffect small" role="status">${say ? `<b>You answered “${esc(say.label)}”.</b> ` : "<b>Answer taken back.</b> "}${esc(Q.effect.text)}${say ? ` <button class="linkbtn" data-unanswer="${say.id}" ${this.host.busy() ? "disabled" : ""}>Take it back</button>` : ""}</div>`
      : "";
    const line = this.host.busy()
      ? "Working out what your answer changes…"
      : Q.state === "looking"
        ? this.host.stale()
          ? "The board was saved again. The questions are looked for once it is analysed."
          : `Working out which questions matter…${n && (!Q.current || Q.open.some((q) => !q.current)) ? " The board was saved; what is greyed out can be answered in a moment." : ""}`
        : Q.state === "failed"
          ? `The questions could not be worked out: ${Q.message}`
          : Q.state === "unfinished"
            ? Q.message
            : !n
              ? `No open questions${unsure ? `, apart from ${unsure === 1 ? "one" : unsure} you answered “Not sure”` : ""}: no ${unsure ? "other " : ""}answer would change the main list as it is now. That says nothing about how good the board is.`
              : n > rows.length && !rows.length
                ? "One open question, on the problem it is about."
                : "";
    const answered = Q.answered.length
      ? `<details class="qdone" ${this.openAnswers ? "open" : ""}><summary class="small muted">Your answers (${Q.answered.length})</summary><ul>${Q.answered
          .map((e) => `<li class="small"><div>${esc(e.text)}</div><div><b>${esc(e.label)}</b> ${e.answers.length ? `<button class="linkbtn" data-change="${e.id}" aria-expanded="${this.changing === e.id}">Change</button> ` : ""}<button class="linkbtn" data-unanswer="${e.id}" ${off ? "disabled" : ""}>Take it back</button></div>
            ${this.changing === e.id ? this.choices(e.id, e.answers, off, e.answer) : ""}</li>`)
          .join("")}</ul></details>`
      : "";
    return `${rows.length ? `<h2>${n === 1 ? "One question" : `${n} questions`}${n > rows.length ? ` <button class="linkbtn small" data-goto="${Q.open.find((q) => !rows.includes(q))!.id}">one is on the problem it is about</button>` : ""}</h2><p class="small muted">Answers change the order of the problems. "Not sure" is fine.</p><ul class="qlist">${rows.map((q) => this.row(q, q.id === this.opened)).join("")}</ul>` : ""}
      ${last}${line ? `<div class="small muted">${esc(line)}${n && !rows.length ? ` <button class="linkbtn" data-goto="${Q.open[0].id}">Go to it</button>` : ""}</div>` : ""}${answered}`;
  }
}
