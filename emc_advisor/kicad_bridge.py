"""'Show me in KiCad': select a finding's items in the running PCB editor over the IPC API.

Needs KiCad 9+ with Preferences > Plugins > "Enable KiCad API" switched on and the
board open in the PCB editor. Selecting and zooming (via the zoomFitSelection tool
action) were confirmed on KiCad 9.0.1, which lacks GetItemsById: items are found by
listing them instead.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from pathlib import Path

ZOOM_ACTIONS = ("common.Control.zoomFitSelection",)


class KiCadUnavailable(RuntimeError):
    pass


class KiCadBusy(KiCadUnavailable):
    """The user is routing, dragging or in a dialog: KiCad takes no call then."""


def _connect(timeout_ms: int = 1500, board_path: str | None = None):
    """``board_path``: with several KiCads running, the one that has this board open; the usual one if none is known to."""
    try:
        from kipy import KiCad
        from kipy.errors import ApiError  # noqa: F401
    except ImportError as e:  # pragma: no cover
        raise KiCadUnavailable("kicad-python is not installed in this environment") from e
    try:
        sock = _home(board_path) if board_path else None
        kicad = KiCad(client_name="emc-advisor", timeout_ms=timeout_ms, **({"socket_path": f"ipc://{sock}"} if sock else {}))
        kicad.ping()
        return kicad
    except Exception as e:
        raise KiCadUnavailable(
            "Could not reach KiCad. Open the board in the PCB editor and enable "
            "Preferences > Plugins > Enable KiCad API, then try again."
        ) from e


def _doc_path(b) -> str | None:
    try:
        proj = b._doc.project.path
        return str(Path(proj) / b.name) if proj else None
    except Exception:
        return None


def status(board_path: str | None) -> dict:
    try:
        kicad = _connect(board_path=board_path)
    except KiCadUnavailable as e:
        return {"connected": False, "message": str(e)}
    out = {"connected": True, "version": str(kicad.get_version())}
    try:
        b = kicad.get_board()
        out["open_board"] = b.name
        out["open_path"] = _doc_path(b)
        if board_path:
            if out["open_path"]:
                out["same_board"] = Path(out["open_path"]).resolve() == Path(board_path).resolve()
            else:
                out["same_board"] = Path(board_path).name == b.name
    except Exception as e:
        out["open_board"] = None
        out["busy"] = "busy" in str(e).lower()  # a dialog or a tool is open: which board it has is not known
        out["message"] = f"KiCad is running but no board is open in the PCB editor ({type(e).__name__})."
    return out


BUSY_WAIT_S = 8.0


def _patient(call, what: str):
    """Run a KiCad call, waiting out "KiCad is busy" (it says so while a dialog or an interactive
    tool is open, or while it is still loading) for up to BUSY_WAIT_S."""
    def run():
        t0 = time.monotonic()
        while True:
            try:
                return call()
            except Exception as e:
                if "busy" not in str(e).lower() or time.monotonic() - t0 > BUSY_WAIT_S:
                    if "busy" in str(e).lower():
                        raise KiCadUnavailable(
                            f"KiCad stayed busy for {BUSY_WAIT_S:.0f} s and could not {what}. In the PCB editor press Esc "
                            "(a zone or item selected with its edit handles, or a running tool, blocks KiCad's API), close any "
                            "open dialog, and try again. If the PCB editor window is closed, open it from the project window: "
                            "KiCad keeps the board loaded there.") from e
                    raise
                time.sleep(0.4)
    return run


def reload_hook(board_path: str):
    """When KiCad's PCB editor has exactly this board open, return (save, reload) callables;
    otherwise None. Save is what Ctrl+S does; reload is File > Revert (reads the file again).
    Both wait while KiCad is busy and allow a large board 60 s."""
    try:
        kicad = _connect(timeout_ms=60000, board_path=board_path)
        b = kicad.get_board()
    except Exception:
        return None
    p = _doc_path(b)
    if not p or Path(p).resolve() != Path(board_path).resolve():
        return None
    return _patient(b.save, "save the board"), _patient(b.revert, "reload the board")


def refill(board_path: str) -> dict:
    """Have KiCad refill every zone of this board and save it, so the file on disk has current
    fills (kicad-cli 9.0 cannot refill). Only when KiCad has exactly this board open."""
    try:
        kicad = _connect(timeout_ms=60000, board_path=board_path)
        b = kicad.get_board()
    except Exception as e:
        return {"ok": False, "reason": f"KiCad is not reachable ({e})"}
    p = _doc_path(b)
    if not p or Path(p).resolve() != Path(board_path).resolve():
        return {"ok": False, "reason": "KiCad does not have this board open"}
    try:
        _patient(b.save, "save the board")()  # keep what you have in KiCad; the refill then starts from the same board
        _patient(lambda: b.refill_zones(block=True, max_poll_seconds=120), "refill the zones")()
        _patient(b.save, "save the board")()
    except Exception as e:
        msg = str(e)
        if "busy" in msg.lower():
            msg = "KiCad is busy: press Esc in the PCB editor (a selected zone or a running tool blocks it) or close the open dialog, then try again"
        return {"ok": False, "reason": msg}
    return {"ok": True}


FREE_WAIT_S = 2.5  # after a click on the page: long enough for a tool that is just ending, short enough to wait for


def when_free(board_path: str):
    """The open board, once KiCad takes calls; KiCadBusy, in words for the page, if it does not soon. Asked before anything
    is touched: KiCad refuses everything while a tool runs, a dialog is open or an item has its edit handles."""
    t0 = time.monotonic()
    while True:
        try:
            return open_board(board_path)
        except KiCadBusy as e:
            if time.monotonic() - t0 > FREE_WAIT_S:
                raise KiCadBusy("KiCad is in the middle of something, so nothing was done there. In its PCB editor press Esc once or twice "
                                "(a running tool or a selected zone blocks it), or close the open dialog, then click again.") from e
        time.sleep(0.3)


def _find_items(board, ids, wanted: set[str]) -> list:
    """Items by uuid. KiCad 9.0.1 has no GetItemsById handler, so fall back to listing."""
    try:
        return list(board.get_items_by_id(ids))
    except Exception:
        pass
    found = []
    for getter in ("get_vias", "get_tracks", "get_footprints", "get_zones", "get_pads", "get_shapes"):
        try:
            for it in getattr(board, getter)():
                if it.id.value in wanted:
                    found.append(it)
        except Exception:
            continue
    return found


def select(board_path: str, uuids: list[str], zoom: bool = True) -> dict:
    from kipy.proto.common.types import KIID

    board = when_free(board_path)
    kicad = _connect(timeout_ms=10000, board_path=board_path)
    ids = []
    for u in uuids:
        k = KIID()
        k.value = u
        ids.append(k)
    items = _find_items(board, ids, set(uuids)) if ids else []
    _now(board.clear_selection)
    if items:
        _now(lambda: board.add_to_selection(items))
    zoomed = False
    if zoom and items:
        for action in ZOOM_ACTIONS:
            try:
                kicad.run_action(action)
                zoomed = True
                break
            except Exception:
                continue
    return {"selected": len(items), "requested": len(set(uuids)), "zoomed": zoomed}


class _Id:
    """All that KiCad needs of an item to select it."""

    def __init__(self, uuid: str) -> None:
        self.id = _ids([uuid])[0]


def _now(call):
    """One call for an agent: it never waits for a busy user."""
    try:
        return call()
    except Exception as e:
        if "busy" in str(e).lower():
            raise KiCadBusy("the user is in the middle of something in KiCad (routing, dragging, a dialog, or an item with edit handles), so nothing was touched") from e
        if isinstance(e, KiCadUnavailable):
            raise
        raise KiCadUnavailable(f"KiCad did not take it ({type(e).__name__})") from e


def open_board(board_path: str):
    """The board as KiCad has it open; KiCadBusy while a tool or a dialog is active. KiCad 9 answers many questions then as well (its layers, its
    selection, the whole board), so it is asked for something that it does refuse: the outline of no item at all."""
    board = _now(lambda: _board_for(board_path))
    _now(lambda: board.get_item_bounding_box([]))
    return board


def _done(kicad, action: str) -> bool:
    """Run a KiCad action; False if KiCad does not know it (it says so in the answer, not with an error)."""
    from kipy.proto.common.commands import editor_commands_pb2 as ec

    r = _now(lambda: kicad.run_action(action))
    return getattr(r, "status", None) == ec.RunActionStatus.RAS_OK


def look(board_path: str) -> dict:
    """The view as it is: visible layers, active layer, the uuids of the selection. KiCad does not tell where it is zoomed."""
    board = open_board(board_path)
    return {"layers": [int(x) for x in _now(board.get_visible_layers)], "active": int(_now(board.get_active_layer)), "selection": [i.id.value for i in _now(board.get_selection)]}


def show(board_path: str, select: list[str] | None, frame: list[str], whole: bool, layers: list[int] | None, active: int | str, highlight: bool, selection: list[str], front: bool, clear: bool = False) -> dict:
    """Only the view: layers, zoom, highlight, selection. ``frame``: items to zoom to; ``select``: what is selected at the end, or None or [] to
    keep ``selection``, what the user had. No commit, no item is made or changed."""
    kicad = _now(lambda: _connect(timeout_ms=10000, board_path=board_path))
    board = _now(lambda: _board_for(board_path))
    out = {"zoomed": False, "selected": 0, "asked": len(select or []), "highlighted": False, "layers_set": layers is not None, "active_set": active != "", "front": False}
    if layers is not None:
        _now(lambda: board.set_visible_layers(layers))
    if active != "":
        _now(lambda: board.set_active_layer(active if isinstance(active, int) else layer_id(active)))
    if clear:
        _done(kicad, CLEAR_HIGHLIGHT_ACTIONS[0])
    if whole:
        out["zoomed"] = _done(kicad, "common.Control.zoomFitObjects")
    if frame or select is not None:
        final = select or selection
        try:
            if frame:
                _now(board.clear_selection)
                got = _now(lambda: board.add_to_selection([_Id(u) for u in frame]))
                out["zoomed"] = bool(got) and _done(kicad, ZOOM_ACTIONS[0])
        finally:  # whatever happened, the user does not keep our helpers selected
            _now(board.clear_selection)
            got = _now(lambda: board.add_to_selection([_Id(u) for u in final])) if final else []
        out["selected"] = len(got)
        if highlight and got:
            out["highlighted"] = _done(kicad, HIGHLIGHT_ACTIONS[0])
    if front:
        out["front"] = raise_window(board_path, "board")["app"]
    try:
        return out | {"layers": [int(x) for x in _now(board.get_visible_layers)], "active": int(_now(board.get_active_layer)), "handles": False}
    except KiCadBusy:  # one shape or zone is selected now: KiCad shows its edit handles and takes no more commands until it is let go
        return out | {"layers": layers, "active": None, "handles": True}


GUIDE_LAYER = "BL_Cmts_User"  # User.Comments: never fabricated


def bring_to_front() -> bool:
    """Bring KiCad's windows forward (no Accessibility permission needed). Whether they came is not looked at."""
    try:
        subprocess.run(["osascript", "-e", 'tell application id "org.kicad.kicad" to activate'],
                       capture_output=True, timeout=5)
        return True
    except Exception:
        return False


SCHEMATIC_WINDOW = "pcbnew.EditorControl.showEeschema"  # the board editor's "Switch to Schematic Editor"
FRONT_S = 3.0  # later than this after the click, the user may be typing somewhere else
CLICK_S = 8.0  # own choice: the same where KiCad has work to do first (select, draw the guide) and the user waits for its window


def sockets() -> list[Path]:
    """The API socket of every KiCad that runs: api.sock, and api-<process>.sock for further ones."""
    return sorted(Path("/tmp/kicad").glob("api*.sock"))


def _pid(sock: Path) -> int | None:
    """The process behind a socket."""
    if m := re.fullmatch(r"api-(\d+)\.sock", sock.name):
        return int(m[1])
    try:
        got = subprocess.run(["lsof", "-t", str(sock)], capture_output=True, text=True, timeout=2).stdout.split()
        return int(got[0]) if len(got) == 1 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _kicad_at(sock: Path):
    from kipy import KiCad

    return KiCad(socket_path=f"ipc://{sock}", client_name="emc-advisor", timeout_ms=700)


def _home(board_path: str) -> Path | None:
    """The socket of the KiCad that has this board open, if several run and one is known to."""
    if "KICAD_API_SOCKET" in os.environ or len(socks := sockets()) < 2:
        return None
    return next((s for s in socks if _has(s, board_path)), None)


def _has(sock: Path, board_path: str) -> bool:
    try:
        p = _doc_path(_kicad_at(sock).get_board())
        return bool(p) and Path(p).resolve() == Path(board_path).resolve()
    except Exception:  # busy, another program's socket, or no board open there
        return False


def _activate(pid: int, every: bool = False) -> bool:
    """Bring exactly this process forward, and look whether it came. ``every``: all its windows, not only the one used last. No Accessibility
    permission: that is only needed to touch single windows from outside."""
    js = ("ObjC.import('AppKit'); function run(a) { const p = $.NSRunningApplication.runningApplicationWithProcessIdentifier(parseInt(a[0]));"
          " if (!p || p.isNil()) return 'no'; p.activateWithOptions(parseInt(a[1])); for (let i = 0; i < 10; i++) { $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.05));"
          " if ($.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier == parseInt(a[0])) return 'yes'; } return 'no'; }")
    try:
        return subprocess.run(["osascript", "-l", "JavaScript", "-e", js, str(pid), "3" if every else "2"], capture_output=True, text=True, timeout=3).stdout.strip() == "yes"
    except (OSError, subprocess.SubprocessError):
        return False


def _program(pid: int) -> str:
    """"kicad" (the project window and all its editors), "pcbnew" (a board editor of its own), or what else it is."""
    try:
        return Path(subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=2).stdout.strip()).name
    except (OSError, subprocess.SubprocessError):
        return ""


def raise_window(board_path: str, window: str, since: float | None = None, within: float | None = None) -> dict:
    """Bring the "schematic" or the "board" window of the KiCad that has this board open to the front. Only for a click of the user, right after
    it: not later than ``within`` seconds after ``since`` (now). With two KiCads, only the one with this board moves; if none can be told to be
    it, nothing does. Returns {"app": that KiCad came forward, "raised": and this window is surely on top of its others}. KiCad has an action that
    raises the schematic, none for the board: of the board that is only sure where the program has no other editor."""
    t0, within, no = time.monotonic() if since is None else since, FRONT_S if within is None else within, {"app": False, "raised": False}
    socks = sockets()
    for sock in socks:
        if time.monotonic() - t0 > within:
            return no
        if not _has(sock, board_path) or (pid := _pid(sock)) is None:
            continue
        try:
            if window == "schematic" and not _done(_kicad_at(sock), SCHEMATIC_WINDOW) or time.monotonic() - t0 > within:
                return no
        except Exception:
            return no
        app = _activate(pid, every=window == "board")
        if not app and len(socks) == 1 and _program(pid) == "kicad":  # the other way starts the main program if it is not the one that runs
            app = bring_to_front() and _activate(pid, every=window == "board")
        return {"app": app, "raised": app and (window == "schematic" or _program(pid) == "pcbnew")}
    return no


def _ids(uuids):
    from kipy.proto.common.types import KIID

    out = []
    for u in uuids:
        k = KIID()
        k.value = u
        out.append(k)
    return out


def clear_guides(board_path: str, guide_ids: list[str]) -> int:
    """Remove guide lines this advisor drew in KiCad earlier (by uuid). Returns how many went.
    One that was put on another layer is the user's now and stays."""
    if not guide_ids:
        return 0
    board = _board_for(board_path)
    ours = layer_id("User.Comments")
    items = [i for i in _find_items(board, _ids(guide_ids), set(guide_ids)) if int(i.layer) == ours]
    if not items:
        return 0
    c = board.begin_commit()
    board.remove_items(items)
    board.push_commit(c, "EMC advisor: remove reroute guide")
    return len(items)


def _board_for(board_path: str):
    kicad = _connect(timeout_ms=60000, board_path=board_path)
    try:
        board = kicad.get_board()
    except Exception as e:
        if "busy" in str(e).lower():
            raise KiCadBusy("KiCad is busy with a tool or a dialog") from e
        raise KiCadUnavailable("KiCad is running but no board is open in the PCB editor.") from e
    p = _doc_path(board)
    if (p and Path(p).resolve() != Path(board_path).resolve()) or (not p and Path(board_path).name != board.name):
        raise KiCadUnavailable(f"KiCad has '{board.name}' open, not '{Path(board_path).name}'.")
    return board


HIGHLIGHT_ACTIONS = ("pcbnew.EditorControl.highlightNetSelection",)
CLEAR_HIGHLIGHT_ACTIONS = ("pcbnew.EditorControl.clearHighlight",)


def layer_id(name: str) -> int:
    """AttributeError: no such layer."""
    return int(_layer_id(name))


def _layer_id(name: str):
    from kipy.proto.board import board_types_pb2 as bt

    special = {"User.Comments": "BL_Cmts_User", "Edge.Cuts": "BL_Edge_Cuts", "User.Drawings": "BL_Dwgs_User"}
    return getattr(bt.BoardLayer, special.get(name) or "BL_" + name.replace(".", "_"))


def _run(kicad, actions) -> bool:
    for action in actions:
        try:
            kicad.run_action(action)
            return True
        except Exception:
            continue
    return False


def restore_view(board_path: str, layers: list[int] | None) -> dict:
    """Undo what a hand-off did to KiCad's view: the layers it showed and the net it highlighted."""
    kicad = _connect(timeout_ms=60000, board_path=board_path)
    board = _patient(lambda: _board_for(board_path), "find the board")()
    if layers:
        board.set_visible_layers(layers)
    return {"layers": bool(layers), "highlight_cleared": _run(kicad, CLEAR_HIGHLIGHT_ACTIONS)}


def handoff(board_path: str, rip: list[str], focus: list[str], guide_rings: list[list], layer: str | None,
            label: str, view_layers: list[str] | None = None) -> dict:
    """Hand a reroute to KiCad: draw the guide (outlines of the plane gaps to route around) on
    User.Comments, take up the ``rip`` segments (one commit: Ctrl+Z in KiCad puts them back),
    make ``layer`` the active layer, zoom to the spot and bring KiCad forward."""
    from kipy.board_types import BoardSegment
    from kipy.geometry import Vector2
    from kipy.proto.board import board_types_pb2 as bt

    since = time.monotonic()
    kicad = _connect(timeout_ms=60000, board_path=board_path)
    board = _patient(lambda: _board_for(board_path), "find the board")()
    guide = []
    for ring in guide_rings:
        for (x0, y0), (x1, y1) in zip(ring, ring[1:]):
            s = BoardSegment()
            s.layer = getattr(bt.BoardLayer, GUIDE_LAYER)
            s.start = Vector2.from_xy_mm(x0, y0)
            s.end = Vector2.from_xy_mm(x1, y1)
            try:
                s.attributes.stroke.width = int(0.12e6)
            except Exception:
                pass
            guide.append(s)
    made = []
    if guide:
        c = board.begin_commit()
        made = board.create_items(guide)
        board.push_commit(c, f"EMC advisor: reroute guide for {label}")
    ripped = 0
    focus_items = _find_items(board, _ids(focus), set(focus)) if focus else []
    # show only what the reroute needs: the trace's layer(s), the planes it returns on, the guide
    shown_before, shown = None, []
    if view_layers:
        try:
            shown_before = [int(l) for l in board.get_visible_layers()]
            want = []
            for n in [*view_layers, "User.Comments", "Edge.Cuts"]:
                try:
                    lid = int(_layer_id(n))
                except AttributeError:
                    continue
                if lid not in want:
                    want.append(lid)
            board.set_visible_layers(want)
            shown = [n for n in dict.fromkeys([*view_layers, "User.Comments", "Edge.Cuts"])]
        except Exception:
            shown_before = None
    # highlight the net (before taking anything up: KiCad highlights by net, so it stays lit)
    highlighted = False
    if focus_items:
        board.clear_selection()
        board.add_to_selection(focus_items)
        highlighted = _run(kicad, HIGHLIGHT_ACTIONS)
        board.clear_selection()
    if rip:
        items = _find_items(board, _ids(rip), set(rip))
        if items:
            c = board.begin_commit()
            board.remove_items(items)
            board.push_commit(c, f"EMC advisor: take up {label} to reroute")
            ripped = len(items)
    if layer:
        try:
            board.set_active_layer(_layer_id(layer))
        except Exception:
            pass
    # zoom: select what frames the spot (what is left of the trace, and the guide), zoom, then let go
    board.clear_selection()
    frame = [*made, *focus_items] or made
    if frame:
        board.add_to_selection(frame)
        for action in ZOOM_ACTIONS:
            try:
                kicad.run_action(action)
                break
            except Exception:
                continue
        board.clear_selection()
    front = raise_window(board_path, "board", since, CLICK_S)
    return {"front": front, "guide_ids": [str(m.id.value) for m in made], "ripped": ripped, "guide_lines": len(made),
            "shown_before": shown_before, "shown": shown, "highlighted": highlighted}
