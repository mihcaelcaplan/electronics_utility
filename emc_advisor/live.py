"""The board as KiCad has it now, saved or not: what makes an agent see an edit while it is made.

While somebody asks for news, and for a while after, KiCad is asked for its board about once a second (less often if that takes it long; also while a tool is
active, for the router stays so between two traces). What it has and the file has not is listed with every answer. Told by itself is only what matters: the edit has come to
rest, tore nothing, and one of the quick checks says something else because of it. The rest waits for the save. The block told then is
the same block after the save, so nothing is said twice. Nothing here writes, and no full analysis runs on a board that is not saved."""

from __future__ import annotations

import hashlib
import re
import threading
import time
from contextlib import suppress

from . import kicad_bridge
from .analysis import build_context
from .checks import check_return_gap
from .board import load_board
from .fab_export import _written_again
from .facts import Facts
from .halfway import halfway
from .items import Reader, edits, lines as item_lines
from .joins import DRAWN
from .loops import loop_view
from .project import load_setup

PERIOD_S, SHARE, SETTLE_S = 0.7, 10.0, 1.5  # own choices: how often, at most a tenth of KiCad's time, and how long an edit rests before it is judged
ASKED_S, AWAY_S, IDLE_S, MAX_LINES, MANY = 5.0, 1200.0, 3.0, 6, 60  # nobody waits for an answer after ASKED_S: then it looks every IDLE_S, and ends after AWAY_S


class Live:
    def __init__(self, the_state, watch) -> None:
        self.the_state, self.watch = the_state, watch
        self.reader = Reader()
        self.asked = 0.0
        self.worker: threading.Thread | None = None
        self.lock = threading.Lock()
        self.now: dict = {}  # {"path", "at", "state": edits | none | busy | away | unlike, "n", "lines", "why", "since", "ms"}
        self.text = self.done = None  # hash of the last board, and of the last one that was judged
        self.since = 0.0  # when the board last became another one
        self.version, self.new = None, []
        self.said = ""  # why ``current`` had nothing
        self.at_once = False  # somebody waits for the next look
        self.told: set = set()  # the edits without a result that were told as settled
        self.same: dict[str, bool] = {}  # file sha1 -> does KiCad write this file as it is

    def ask(self, path) -> None:
        """Somebody wants news: look, and go on looking for a while."""
        with self.lock:
            self.asked = time.monotonic()
            if self.now.get("path") != path:
                self.now, self.text, self.done, self.version = {}, None, None, None
            if not (self.worker and self.worker.is_alive()):
                self.worker = threading.Thread(target=self._run, args=(path,), daemon=True)
                self.worker.start()

    def waited_for(self) -> bool:
        return time.monotonic() - self.asked < ASKED_S

    def seen(self, path) -> dict | None:
        n = self.now
        if n.get("path") != path or time.monotonic() - n["at"] > 4 * IDLE_S + n.get("ms", 0) * SHARE / 1000:
            return None
        return {**{k: n[k] for k in ("state", "n", "more", "lines", "why", "ms", "judged", "error", "at_work") if k in n}, "rest": round(time.monotonic() - self.since, 1)}

    def current(self, path):
        """(the board as KiCad has it now, the ids of what is not in the file yet), or None: it has nothing unsaved, or does not say."""
        t = time.monotonic()
        self.ask(path)
        self.at_once = True
        while (n := self.now).get("path") != path or n["at"] < t:
            if time.monotonic() - t > (8 if self.now else 30):  # the first look has the start of the advisor beside it
                self.said = f"KiCad was not looked at within 8 s; last: {self.now or 'nothing'}; worker {bool(self.worker and self.worker.is_alive())}"[:300]
                return None
            time.sleep(0.05)
        self.said = n["state"] + (f" ({n['error']})" if n.get("error") else "")
        return (self.version, self.new) if n["state"] == "edits" else None

    def _run(self, path) -> None:
        while time.monotonic() - self.asked < AWAY_S and self.the_state().path == path:
            t = time.monotonic()
            self.watch.tick(path)  # saves too are dealt with while nobody waits
            try:
                got = self._look(path)
            except kicad_bridge.KiCadBusy:
                self.since = time.monotonic()  # a tool is active: the edit has not come to rest
                got = {"state": "busy"}
            except kicad_bridge.KiCadUnavailable:
                got = {"state": "away"}
            except Exception as e:  # an extra: the file is looked at in any case
                got = {"state": "failed", "error": f"{type(e).__name__}: {e}"[:200]}
            self.now = {**got, "path": path, "at": time.monotonic()}
            if got["state"] in ("busy", "edits") or got.get("at_work"):
                self.the_state().feed.at_work(path)
            until = t + max(PERIOD_S, got.get("ms", 0) * SHARE / 1000)
            while not self.at_once and time.monotonic() < (until if self.waited_for() else max(until, t + IDLE_S)):
                time.sleep(0.05)
            self.at_once = False

    def _look(self, path) -> dict:
        live, at_work, ms = self._ask_kicad(path)
        data, pro = path.read_bytes(), path.with_suffix(".kicad_pro")
        project = pro.read_bytes() if pro.exists() else None
        key = hashlib.sha1(live).hexdigest() + hashlib.sha1(data).hexdigest()
        if key != self.text:
            if self.text is None or key[:40] != self.text[:40]:
                self.since = time.monotonic()
            self.found = self._compare(path, data, live, project)
            self.text = key  # only now: what went wrong is tried again
        if self.found["state"] in ("edits", "none") and self.done != key[:40] and self._judge(path):
            self.done = key[:40]
        return {**self.found, "ms": ms, "at_work": at_work}

    @staticmethod
    def _ask_kicad(path) -> tuple[bytes, bool, int]:
        """(the board as KiCad has it, is a tool or a dialog active there, how many ms KiCad was kept busy). What is only being drawn is not in it yet."""
        board = kicad_bridge._now(lambda: kicad_bridge._board_for(str(path)))
        t = time.monotonic()
        live = kicad_bridge._now(board.get_as_string).encode()
        ms = round((time.monotonic() - t) * 1000)
        try:
            kicad_bridge._now(lambda: board.get_item_bounding_box([]))
            return live, False, ms
        except kicad_bridge.KiCadBusy:
            return live, True, ms  # KiCad lets one wait for this answer, but does nothing meanwhile

    def _compare(self, path, data: bytes, live: bytes, project) -> dict:
        from .feed import Version

        items, saved = self.reader.read(live, project), self.reader.read(data, project)
        es = edits(saved, items)[0]
        sha = hashlib.sha1(data).hexdigest()
        if len(es) > MANY and sha not in self.same:  # another version's file comes back from KiCad with hundreds of items changed. To tell takes seconds
            again = _written_again(data, project)
            self.same[sha] = again is not None and not edits(saved, self.reader.read(again, project))[0]
        elif not es:
            self.same[sha] = True
        if not self.same.get(sha, True):
            return {"state": "unlike"}
        self.version = Version(load_board(path, live, items.root), items, hashlib.sha1(live).hexdigest()[:8], time.time(), live=bool(es))
        self.new = [u for e in es if e.new is not None for u in e.uids if u]
        out = {"state": "edits" if es else "none", "n": len(es), "lines": [x for x, _ in item_lines(es)[:MAX_LINES]], "more": sum(k for _, k in item_lines(es)[MAX_LINES:]), "why": []}
        if es and (m := self.the_state().feed.marks.get(path)):
            blocks, quiet = self._blocks(m)[:2]
            out["why"] = halfway(m.now.board, self.version.board, blocks, quiet)[1][:4]
        return out

    def _blocks(self, m):
        from .feed import _roles, _values, _watched, blocks_of

        roles = _roles(m.base.result)
        quiet = {n for n, r in roles.items() if r == "ground"}
        return blocks_of(m.now, self.version, roles, _watched([m.loops], m.base.result))[0], quiet, _values(m.now.board, self.version.board)

    def _on_the_page(self, m, blocks: list) -> None:
        """While nobody waits in a chat, what got worse stands as one line on the advisor's page; it goes when the edit is undone."""
        state = self.the_state()
        bad = [(b, r) for b in blocks for r in b.rows if r.key[1] in ("new", "worse")]
        mine = (state.feed.pointer or {}).get("live")
        if bad and not self.waited_for():
            b, r = bad[0]
            n = m.open[b.ident()].n
            kept = state.feed.blocks[n]
            state.feed.pointer = {"id": f"b:{n}", "label": "your unsaved edit", "note": _plain(r.short)[:200], "bbox": kept["bbox"], "uuids": kept["uuids"][:500], "at": time.time(),
                                  "live": True, "n": (state.feed.pointer or {"n": 0})["n"] + 1}
        elif mine and not bad:
            state.feed.pointer = None

    def _judge(self, path) -> bool:
        """The quick checks on an edit that rests. True if it was dealt with."""
        from .feed import attach, place, quick_checks, quick_rows

        feed, v = self.the_state().feed, self.version
        m = feed.marks.get(path)
        if m is None or self.watch.worker and self.watch.worker.is_alive():
            return False
        if self.found["why"]:
            return True  # in the middle of it
        if self.found["state"] == "none" and not (m.last and m.last.live):
            return True  # it is the file, and the file is dealt with there
        blocks, quiet, values = self._blocks(m)
        big = blocks  # however small the edit is: what the checks say of it decides
        if big:
            ctx = build_context(v.board, load_setup(path))[0]
            view = loop_view(ctx)
            quick = quick_rows(m, quick_checks(ctx, m.base)[0], view, v.board) + (gap_rows(m, ctx, v.board) if m.good is m.base else [])
            attach(big, quick, [], quiet, alone=False)
            drawn = next((b for b in big if any(e.kind.startswith("gr_") for e in b.edits)), None)
            if drawn:  # a drawn line has no net by which its result could be tied to it
                drawn.rows += [r for r in quick if DRAWN in r.short and not any(r in b.rows for b in big)]
            with suppress(Exception):
                place(big, Facts(ctx, m.loops, bool(stale_fills_of(v.board)), m.now.board))
        time.sleep(max(0.0, self.since + SETTLE_S - time.monotonic()))  # the checks ran while the edit came to rest: is it still the same one?
        if hashlib.sha1(self._ask_kicad(path)[0]).hexdigest() != self.text[:40]:
            return False
        self.found["judged"] = True
        with feed.lock:
            if feed.marks.get(path) is not m or self.watch.worker and self.watch.worker.is_alive():
                return False
            if tell := [b for b in big if b.rows or b.ident() in m.open]:
                feed._tell(path, m, v, tell, values, quiet, False)
                m.last = v
                self._on_the_page(m, tell)
            elif m.open and m.last and m.last.live:
                feed._tell(path, m, v, [], values, quiet, False)
                m.last = None
                self._on_the_page(m, [])
            if rest := [b for b in big if not b.rows and b.ident() not in m.open and b.ident() not in self.told]:
                self.told |= {b.ident() for b in rest}
                feed.settled(path, v, rest, values)
            self.told &= {b.ident() for b in big}  # taken back and made again is told again
        return True


def _plain(row: str) -> str:
    """A result as the user reads it, without the ids and labels that are for an agent."""
    row = re.sub(r"^QUICK (LOOP )?[A-Z ]*([fl]:\w+ )?", "", row).replace("->", "→")
    return re.sub(r'"(?:/[^"/]*)*/([^"/]+)"', r"\1", row)  # the name as the page writes it, without its sheet


def gap_rows(m, ctx, board) -> list:
    """Gaps under fast traces, on a board that was not refilled. The copper these traces have their reference in is mostly on layers the user
    does not draw on: its fill is as good as before. Where it is not, the refill says so."""
    from .compare import compare
    from .feed import quick_rows
    from .unfinished import judged

    mine = lambda f: f["check"] == "return_gap"  # noqa: E731
    found = [{**f.to_dict(), "decision": None} for f in judged(ctx, check_return_gap(ctx)) if f.check == "return_gap"]
    d = compare({**m.base.result, "findings": [f for f in m.base.result["findings"] if mine(f)]},
                {**m.base.result, "findings": found, "roles": {n: {**r.to_dict(), "display": ctx.name(n)} for n, r in ctx.roles.items()}}, m.base.board, board, False, [])
    return quick_rows(m, d, m.loops, board)


def stale_fills_of(board) -> list:
    from .compare import stale_fills
    return stale_fills(board, 1)
