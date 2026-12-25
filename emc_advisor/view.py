"""Showing things to the user for an agent: on the advisor's page or in KiCad, and nothing but showing.

The agent says where to go (a finding, loop, block, net, part, point, area). It is worked out here, once, for both. The page asks for
commands (``GET /api/view``) and says what became of them (``POST /api/view/shown``); KiCad is reached through ``kicad_bridge`` only."""

from __future__ import annotations

import subprocess
import threading
import time

import shapely
from fastapi import HTTPException, Request
from pydantic import BaseModel
from shapely.geometry import Point, box

from . import kicad_bridge
from .facts import _net, _shape, sorted_box, zones_of
from .items import atoms, edits
from .quoting import prose, q, ref

KEEP_S = 600.0  # a command waits this long for a page that was open but not visible
TABS = {"review": "Review", "problems": "Rule checks", "loops": "Hot loops", "changes": "Changes", "setup": "Setup", "order": "Order"}  # of the page
OPEN_S, HIDDEN_S, FRESH_S, REPLY_S = 3.0, 90.0, 10.0, 5.0  # a tab that asked this lately is open; may still be there, slowed down by the browser; a command goes stale; the wait for a report
MIN_VIEW_MM, PAD, MAX_SHAPES, MAX_SELECT = 10.0, 0.25, 500, 2000


# ---- where to go ---------------------------------------------------------------------------------------


def roomy(b) -> tuple[float, float, float, float]:
    """The box to show for something: with room around it, and never so near that nothing else is seen."""
    x0, y0, x1, y1 = b
    dx, dy = (max(MIN_VIEW_MM, (hi - lo) * (1 + 2 * PAD)) - (hi - lo) for lo, hi in ((x0, x1), (y0, y1)))
    return x0 - dx / 2, y0 - dy / 2, x1 + dx / 2, y1 + dy / 2


def around(board, want) -> list[str]:
    """Items whose common outline is as near as can be to the box ``want``: KiCad can zoom to a selection only, not to a place."""
    w, hw = box(*want), max(want[2] - want[0], want[3] - want[1])
    cands = [(t.uuid, t.line.buffer(t.width / 2).bounds) for t in board.tracks if t.uuid and not t.graphic] + [(v.uuid, Point(v.at).buffer(v.size / 2).bounds) for v in board.vias if v.uuid]
    cands += [(f.uuid, shapely.union_all([p.poly for p in f.pads]).bounds) for f in board.footprints if f.uuid and f.pads]
    best = None
    for grow in (0.05, 0.25, 0.5, 1, 2, 4):  # larger outlines are allowed only if nothing smaller spans the box
        room = w.buffer(hw * grow, join_style="mitre").bounds
        inside = [c for c in cands if c[1][0] >= room[0] and c[1][1] >= room[1] and c[1][2] <= room[2] and c[1][3] <= room[3]]
        if not inside:
            continue
        ends = [min(inside, key=lambda c: abs(c[1][i] - want[i]) if (c[1][i] <= want[i]) == (i < 2) or c[1][i] == want[i] else hw + abs(c[1][i] - want[i])) for i in range(4)]
        got = shapely.union_all([box(*c[1]) for c in ends]).bounds
        miss = sum(max(0, d) for d in (got[0] - want[0], got[1] - want[1], want[2] - got[2], want[3] - got[3]))
        if best is None or miss < best[0] - 0.05 * hw:
            best = (miss, list(dict.fromkeys(c[0] for c in ends)))
        if miss <= 0.1 * hw:
            break
    return best[1] if best else []


def _of_items(b) -> dict:
    return {x.uuid: x for x in [*b.tracks, *b.vias]} | {f.uuid: f for f in b.footprints} | {p.uuid: p for f in b.footprints for p in f.pads}


def _bounds(shapes) -> tuple | None:
    u = shapely.union_all([s for s in shapes if s is not None])
    return None if u.is_empty else u.bounds


def resolve(to: str, board, pointed, new=()) -> dict:
    """{kind, id, box, label, uuids, nets, parts}; ValueError says what is wrong. ``pointed``: what feed.py knows of an f:, l: or b: id;
    ``new``: the ids of what is not saved yet."""
    kind, _, key = to.strip().partition(":")
    if kind in ("f", "l", "b") and key:
        uuids, bbox, label, nets, refs = pointed(to.strip())
        every = _of_items(board)
        bbox = bbox or _bounds([getattr(every[u], "line", None) or getattr(every[u], "poly", None) or Point(every[u].at) for u in uuids if u in every])
        if bbox is None:
            raise ValueError(f"{q(to)} has no place on the board")
        return {"kind": {"f": "finding", "l": "loop", "b": "area"}[kind], "id": "" if kind == "b" else key, "box": roomy(bbox), "label": f"{to.strip()} {label}", "uuids": uuids, "nets": nets, "parts": refs}
    if kind == "net" and "," in key and key.strip().strip('"') not in board.nets:  # several at once
        each = [resolve(f"net:{x}", board, pointed) for x in key.split(",") if x.strip()]
        b = shapely.union_all([box(*t["box"]) for t in each]).bounds
        return {"kind": "net", "id": each[0]["id"], "box": b, "label": f"{len(each)} nets: {', '.join(q(t['id']) for t in each)}", "uuids": [u for t in each for u in t["uuids"]], "nets": [t["id"] for t in each], "parts": []}
    if kind == "net":
        n = _net(board, key)
        ts, vs = [t for t in board.tracks if t.net == n], [v for v in board.vias if v.net == n]
        ps = [p for f in board.footprints for p in f.pads if p.net == n]
        b = _bounds([t.line for t in ts] + [Point(v.at) for v in vs] + [p.poly for p in ps])
        if b is None:
            raise ValueError(f"{q(n)} has no copper and no pad")
        return {"kind": "net", "id": n, "box": roomy(b), "label": f"net {q(n)}", "uuids": [x.uuid for x in [*ts, *vs, *ps] if not getattr(x, "graphic", False)], "nets": [n], "parts": []}
    if kind == "zone":
        n, layer, found = zones_of(board, key)
        b = _bounds([z.outline for z in found])
        what = f"{len(found)} zones of" if len(found) > 1 else "zone"
        return {"kind": "area", "id": "", "box": roomy(b), "label": f"{what} {q(n)}{f' on {ref(layer)}' if layer else ''}", "uuids": [z.uuid for z in found], "frame": [z.uuid for z in found], "nets": [n], "parts": []}
    if to.strip() == "unsaved":
        if not new:
            raise ValueError("KiCad has nothing unsaved that could be shown")
        every = _of_items(board) | {z.uuid: z for z in board.zones} | {p.uuid: p for p in board.drawn}
        there = [u for u in dict.fromkeys(new) if u in every]
        b = _bounds([getattr(x, "outline", None) or getattr(x, "line", None) or getattr(x, "poly", None) or Point(x.at) for x in map(every.get, there) if not (hasattr(x, "outline") and x.outline is None)])
        return {"kind": "area", "id": "", "box": roomy(b) if b else None, "label": "what is not saved yet", "uuids": list(dict.fromkeys(new)), "frame": list(dict.fromkeys(new)), "nets": [], "parts": []}
    if kind == "part":
        r = key.strip().strip('"')
        f = next((f for f in board.footprints if f.ref == r), None) or next((f for f in board.footprints if ref(f.ref).strip('"') == r), None)
        if f is None:
            raise ValueError(f"{q(r)} is not a part of this board")
        return {"kind": "part", "id": f.ref, "box": roomy(_bounds([p.poly for p in f.pads]) or (*f.at, *f.at)), "label": f"part {ref(f.ref)} {q(f.value)}", "uuids": [f.uuid], "nets": [], "parts": [f.ref]}
    if kind in ("at", "area"):
        xs = [x.strip() for x in key.split(",")]
        try:
            if kind == "at":
                x, y = float(xs[0]), float(xs[1])
                r = float(xs[2]) if len(xs) > 2 else MIN_VIEW_MM / 2
                if not 0 < r <= 500:
                    raise ValueError
                b = (x - r, y - r, x + r, y + r)
            else:
                b = sorted_box(*map(float, xs[-4:]))
                if len(xs) < 4 or not (b[2] > b[0] and b[3] > b[1]):
                    raise ValueError
        except (ValueError, IndexError):
            raise ValueError("write at:X,Y,RADIUS or area:X0,Y0,X1,Y1, in mm") from None
        return {"kind": "area" if kind == "area" else "point", "id": "", "at": [x, y] if kind == "at" else None, "box": b, "label": f"({b[0]:.1f},{b[1]:.1f}) to ({b[2]:.1f},{b[3]:.1f})", "uuids": [], "nets": [], "parts": []}
    if to.strip() == "board":
        return {"kind": "board", "id": "", "box": None, "label": "the whole board", "uuids": [], "nets": [], "parts": []}
    if kind == "tab" and key in TABS:
        return {"kind": "tab", "id": key, "box": None, "label": f"the tab {TABS[key]}", "uuids": [], "nets": [], "parts": []}
    raise ValueError(f"go to f:, l:, b:, net:NAME, zone:NET,LAYER, part:REF, unsaved, at:X,Y,RADIUS, area:X0,Y0,X1,Y1, board or, on the page, tab:{'|'.join(TABS)}")


# ---- what the last save changed, as shapes ----------------------------------------------------------------


def shapes(old, new) -> tuple[list[dict], list[dict], int]:
    """(before, after, how many were left out) of the edits between two versions of the board."""
    parts = [{f.uuid: f for f in v.board.footprints} for v in (old, new)]
    sides: tuple[list, list] = ([], [])
    pts = lambda g: [[round(x, 3), round(y, 3)] for x, y in g]  # noqa: E731
    for e in edits(old.items, new.items)[0]:
        for i, c in enumerate((e.old, e.new)):
            if c is None:
                continue
            if c[0] == "footprint":
                fp = next((parts[i][u] for u in e.uids if u in parts[i]), None)
                sides[i].extend({"type": "polygon", "layer": p.layers[0] if len(p.layers) == 1 else None, "pts": pts(p.poly.exterior.coords), "width": 0} for p in (fp.pads if fp else ()))
                continue
            s = _shape(c)
            if s is None or s.is_empty:
                continue
            layer = (atoms(c, "layer") or [None])[0]
            if c[0] == "via":
                sides[i].append({"type": "circle", "layer": None, "pts": pts(s.coords), "width": float((atoms(c, "size") or [0.6])[0])})
            elif s.geom_type == "LineString":
                sides[i].append({"type": "line", "layer": layer, "pts": pts(s.coords), "width": float((atoms(c, "width") or [0.1])[0])})
            elif s.geom_type == "Polygon":
                sides[i].append({"type": "polygon", "layer": layer, "pts": pts(s.simplify(0.05).exterior.coords), "width": 0})
    n = sum(map(len, sides))
    before = sides[0][:max(MAX_SHAPES // 2, MAX_SHAPES - len(sides[1]))]
    after = sides[1][:MAX_SHAPES - len(before)]
    return before, after, n - len(before) - len(after)


# ---- the page ----------------------------------------------------------------------------------------------


class Pages:
    """The open tabs, the one command for them, and what became of it."""

    def __init__(self) -> None:
        self.news = threading.Condition()
        self.tabs: dict[str, tuple[float, float]] = {}  # id -> (asked last, last used by the user), monotonic
        self.n, self.cmd, self.report, self.late, self.asked = 0, None, None, None, False  # asked: somebody waits for the report
        self.hidden: set[str] = set()  # tabs that said that nobody sees them now
        self.opened = -1e9

    def open(self, within: float = OPEN_S) -> dict:
        t = time.monotonic()
        return {k: used for k, (asked, used) in self.tabs.items() if t - asked <= within}

    def state(self) -> str:
        """For the agent: is anybody looking?"""
        with self.news:
            if n := len(self.open()):
                return f"open in {n} tab{'s' if n > 1 else ''}" + (", but not visible right now" if not set(self.open()) - self.hidden else "")
            return "probably open, but not visible right now" if self.open(HIDDEN_S) else "not open"

    def ask(self, tab: str, idle: float, after: int, hidden: bool = False) -> dict | None:
        with self.news:
            t = time.monotonic()
            self.tabs = {k: v for k, v in self.tabs.items() if t - v[0] <= HIDDEN_S}
            if len(self.tabs) < 50 or tab in self.tabs:
                self.tabs[tab[:64]] = (t, t - max(0.0, idle))
            self.hidden = {x for x in self.hidden if x in self.tabs} - {tab} | ({tab} if hidden and tab in self.tabs else set())
            self.news.notify_all()
            c = self.cmd
            if c is None or c["n"] <= after or time.time() - c["at"] > (KEEP_S if tab in c["known"] else FRESH_S) or c["tab"] not in ("", tab):
                return None
            if not c["tab"] and self._last_used() != tab:
                return None
            c["tab"] = tab  # one command moves one tab
            return {k: v for k, v in c.items() if k not in ("tab", "known")}

    def _last_used(self) -> str:
        """The tab a command goes to: one that can be seen before one that cannot, then the one used last."""
        t = self.open() or self.open(HIDDEN_S)
        return max({k: v for k, v in t.items() if k not in self.hidden} or t, key=t.get)

    def shown(self, tab: str, n: int, report: dict) -> None:
        with self.news:
            if self.cmd is None or self.cmd["n"] != n or self.cmd["tab"] != tab:
                return
            if self.report is None and self.asked:
                self.report = report
            elif report["result"] != "hidden":  # that was said already
                self.report, self.late = report, report | {"n": n, "label": self.cmd.get("label", "")}
            self.news.notify_all()

    def send(self, cmd: dict) -> dict:
        """Give the command to the tab used last; what became of it, and never "shown" unless that tab said so."""
        with self.news:
            if not self.open(HIDDEN_S):  # one that asked a while ago may be busy, or slowed down in a hidden tab: it gets its chance
                return {"result": "no", "why": "the page is not open"}
            self.n += 1
            self.cmd, self.report = {"n": self.n, "at": time.time(), "tab": "", "known": set(self.tabs), **cmd}, None
            if (last := self._last_used()) in self.hidden:  # it is kept for when that tab is visible again
                self.cmd["tab"], self.asked = last, False
                self.news.notify_all()
                return {"result": "hidden", "why": "", "now": "", "n": self.n}
            n, end, self.asked = self.n, time.monotonic() + REPLY_S, True
            while self.report is None and self.n == n and (left := end - time.monotonic()) > 0:
                self.news.wait(left)
            if self.n == n:
                self.asked = False
            if self.n != n:
                return {"result": "no", "why": "another view command came in between"}
            if self.report is None:
                return {"result": "unknown", "why": "" if self.open() else "the page is probably not visible right now"}
            return self.report | {"n": n}

    def launch(self, url: str) -> str:
        """Open the page in the browser, but never a second one."""
        with self.news:
            if self.open():
                return "The page is open already."
            if self.open(HIDDEN_S):
                return "The page was open within the last 90 s and is probably not visible right now, so no second one was opened. Ask the user to bring it forward."
            if time.monotonic() - self.opened < 30:
                return "It was opened a moment ago and has not answered yet. No second one was opened."
            self.opened = time.monotonic()
        p = subprocess.run(["open", url], capture_output=True, text=True, timeout=20)
        if p.returncode:
            return f"The browser could not be opened ({prose(p.stderr, limit=120)})."
        with self.news:
            self.news.wait_for(self.open, timeout=8)
            return "Opened in the user's browser, and it answers." if self.open() else "The browser was told to open it, but the page has not answered yet."


# ---- KiCad ---------------------------------------------------------------------------------------------------


class KiCadView:
    """The user's view in KiCad before the agent's first command, until they change it themselves."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.path, self.before, self.ours = "", None, None

    def show(self, path, board, t: dict | None, layers: str, active: str, front: bool) -> dict:
        with self.lock:
            now = kicad_bridge.look(str(path))
            if self.path != str(path) or self.before is None or self.ours != (now["layers"], now["active"]):
                self.path, self.before = str(path), now
            want = _layers(layers, now["layers"], board)
            drawn = {z.uuid for z in board.zones} - set((t or {}).get("frame", ()))
            r = kicad_bridge.show(str(path), None if t is None else [u for u in t["uuids"] if u and u not in drawn][:MAX_SELECT],
                                  (t["box"] and around(board, t["box"]) or t.get("frame")) if t and (t["box"] or t.get("frame")) else [], bool(t and t["kind"] == "board"), want, active, bool(t and t["kind"] == "net"), now["selection"], front)
            self.ours = (r["layers"], r["active"]) if not r["handles"] else (want or now["layers"], now["active"] if active == "" else kicad_bridge.layer_id(active))
            return r

    def back(self, path, front: bool) -> dict:
        with self.lock:
            if self.before is None or self.path != str(path):
                raise ValueError("nothing was changed in KiCad's view since the advisor started, or it was put back already")
            now, b = kicad_bridge.look(str(path)), self.before
            theirs = self.ours != (now["layers"], now["active"])
            r = kicad_bridge.show(str(path), b["selection"], [], False, None if theirs else b["layers"], "" if theirs else b["active"], False, b["selection"], front, clear=True)
            self.before = self.ours = None
            return r | {"theirs": theirs}


def _layers(text: str, now: list[int], board) -> list[int] | None:
    """``F.Cu,In1.Cu``: these and the board's edge, nothing else. ``+In2.Cu,-B.Cu``: a change of what is on."""
    names = [x.strip() for x in text.split(",") if x.strip()]
    if not names:
        return None
    signs = {x[0] for x in names if x[0] in "+-"}
    if signs and not all(x[0] in "+-" for x in names):
        raise ValueError("layers: either names, or +name and -name, not both")
    ids = {}
    for x in names:
        try:
            ids[x] = kicad_bridge.layer_id(x.lstrip("+-"))
        except AttributeError:
            raise ValueError(f"{q(x.lstrip('+-'))} is not a layer; the copper layers are {', '.join(map(ref, board.copper_layers))}") from None
    if not signs:
        return list(dict.fromkeys([*ids.values(), kicad_bridge.layer_id("Edge.Cuts")]))
    off = {i for x, i in ids.items() if x[0] == "-"}
    return [i for i in dict.fromkeys([*now, *(i for x, i in ids.items() if x[0] == "+")]) if i not in off]


# ---- routes ----------------------------------------------------------------------------------------------------


class ViewReq(BaseModel):
    to: str = ""
    where: str = "page"  # page | kicad
    layers: str = ""
    active: str = ""
    show: str = ""  # before | after: of the finding's drawn fix, or with to="changes" of the last save
    note: str = ""
    front: bool = False
    browser: bool = False


class ShownReq(BaseModel):
    tab: str
    n: int
    result: str
    why: str = ""
    now: str = ""


def add_view_routes(app, the_state, _require, pointed, unsaved=lambda path: None, why=lambda: "") -> Pages:
    pages, kicad = Pages(), KiCadView()
    app.state.pages = pages

    @app.get("/api/view")
    def ask(tab: str, idle: float = 0, after: int = 0, follow: int = 1, hidden: int = 0):
        """The page asks for something to show. ``follow`` is the page's own business: it says "offered" then."""
        return {"session": the_state().session, "cmd": pages.ask(tab, idle, after, bool(hidden))}

    @app.post("/api/view/shown")
    def shown(req: ShownReq):
        """What the page made of it. For the page only: an agent must not be able to say it for the page."""
        if req.result not in ("shown", "offered", "no", "hidden"):
            raise HTTPException(422, "result is shown, offered, hidden or no")
        pages.shown(req.tab, req.n, {"result": req.result, "why": prose(req.why, limit=200), "now": prose(req.now, limit=200)})
        return {"ok": True}

    @app.post("/api/view")
    def view(req: ViewReq, request: Request):
        """Show something. Nothing here changes a board, a file or a decision."""
        path, _ = _require()
        try:
            return {"late": _late(pages)} | (_kicad if req.where == "kicad" else _page)(path, req, request)
        except ValueError as e:
            raise HTTPException(422, str(e))
        except kicad_bridge.KiCadBusy as e:
            return {"late": None, "result": "no", "why": str(e)}
        except kicad_bridge.KiCadUnavailable as e:
            raise HTTPException(503, str(e))

    def _page(path, req: ViewReq, request: Request) -> dict:
        state = the_state()
        if req.to == "open":
            url = f"http://127.0.0.1:{request.url.port}/"
            return {"result": "info", "url": url, "now": pages.launch(url) if req.browser else f"The page is {pages.state()}."}
        now = state.history.current
        cmd: dict = {"sha1": now.result["board"]["fingerprint"]["sha1"], "label": "", "note": prose(req.note, limit=200)}
        if req.to == "back":
            return pages.send(cmd | {"back": True}) | {"label": "the user's own view"}
        if req.to == "changes":
            old, new = _last_two(state.feed, path)
            before, after, cut = shapes(old, new)
            cmd |= {"label": "the last save", "changes": {"at": old.at, "before": before, "after": after, "show": "before" if req.show == "before" else "after"}}
            if b := _bounds([shapely.MultiPoint(s["pts"]) for s in [*before, *after]]):
                cmd["to"] = {"kind": "area", "id": "", "box": list(roomy(b))}
            if cut:
                cmd["note"] = prose(f"{cut} more shapes are not drawn. {req.note}", limit=200)
            if not before and not after:
                raise ValueError("the last save changed nothing that can be drawn")
        elif req.to:
            if req.to.strip() == "unsaved":
                raise ValueError("the page shows the saved board; what is not saved can be shown in KiCad")
            t = resolve(req.to, now.board, pointed)
            cmd |= {"label": prose(t["label"], limit=120), "to": {"kind": t["kind"], "id": t["id"], "box": t["box"] and list(t["box"])} | ({"at": t["at"]} if t.get("at") else {}), "highlight": {"nets": t["nets"][:20], "parts": t["parts"][:50]}}
            if req.show:
                if t["kind"] != "finding":
                    raise ValueError('show="before" or "after" goes with an f: id that has a drawn fix, or with to="changes"')
                cmd["preview"] = req.show
        if req.layers or req.active:
            names = [x.strip() for x in req.layers.split(",") if x.strip()]
            if any(x[0] in "+-" for x in names):
                raise ValueError("on the page, name every layer to show; + and - work in KiCad only")
            if bad := [x for x in [*names, *filter(None, [req.active])] if x not in now.board.copper_layers]:
                raise ValueError(f"{q(bad[0])} is not a copper layer; there are {', '.join(map(ref, now.board.copper_layers))}")
            cmd["layers"] = ({"show": names} if names else {}) | ({"active": req.active} if req.active else {})
        if not {"to", "layers", "changes"} & set(cmd):
            raise ValueError("say where to go, or which layers to show")
        return pages.send(cmd) | {"label": cmd["label"]}

    def _kicad(path, req: ViewReq, request: Request) -> dict:
        if req.to.strip().startswith("tab:"):
            raise ValueError("a tab is on the page, not in KiCad")
        if req.to in ("changes", "open") or req.show:
            raise ValueError("before and after can only be shown on the page, not in KiCad")
        if req.to == "back":
            r = kicad.back(path, req.front)
            return {"result": "shown", "label": "the user's own view", "now": ("the user had changed the layers since, so those were left alone; " if r["theirs"] else "layers and active layer as before; ")
                    + f"selection put back ({r['selected']} items), highlight cleared. KiCad cannot put the zoom back"}
        now = unsaved(path)
        board = now[0].board if now else the_state().history.current.board
        if req.to.strip() == "unsaved" and not now and not why().startswith("none"):
            raise ValueError(f"what is not saved cannot be told just now: {why()}")
        t = resolve(req.to, board, pointed, now[1] if now else ()) if req.to else None
        if t is None and not (req.layers or req.active or req.front):
            raise ValueError("say where to go, or which layers to show")
        r = kicad.show(path, board, t, req.layers, req.active, req.front)
        said = [f"{'zoomed there' if r['zoomed'] else 'NOT zoomed: KiCad did not take it'}"] * bool(t) + ([f"{r['selected']} of {r['asked']} items selected"] if t and t["uuids"] else ["the user's selection kept"] if t else [])
        said += ["the net highlighted"] * r["highlighted"] + ["layers set"] * r["layers_set"] + ["active layer set"] * r["active_set"] + (["KiCad brought to the front"] if r["front"] else [])
        said += ["KiCad shows its edit handles, so it takes no other view command until the user presses Esc there"] * bool(r.get("handles"))
        return {"result": "shown" if not t or r["zoomed"] else "no", "label": t["label"] if t else "", "now": "; ".join(said) + (". Places are those of the board as KiCad has it now, not saved" if now else ""), "why": "" if not t or r["zoomed"] else "KiCad did not zoom"}

    return pages


def _late(pages: Pages) -> dict | None:
    """What the page said after the agent had its answer, e.g. that the user pressed Show. Told once."""
    with pages.news:
        r, pages.late = pages.late, None
        return r


def _last_two(feed, path):
    with feed.lock:
        past, new = list(feed.past.get(path, ())), feed.newest.get(path)
    new = new or (past[-1] if past else None)
    old = next((v for v in reversed(past) if new and v.sha != new.sha), None)
    if old is None:
        raise ValueError("no earlier save is known since the advisor started")
    return old, new
