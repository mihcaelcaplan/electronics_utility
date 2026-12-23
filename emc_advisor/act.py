"""KiCad's own Save and Revert for an agent, each only after the user asked for it. Opening and refilling have their routes in ``server.py``.

A reload throws away what was not saved. So it is measured first (KiCad hands out the board as it has it, and it is compared with the
file), said, and done only when it is asked for again and nothing has been added since."""

from __future__ import annotations

from fastapi import HTTPException
from pydantic import BaseModel

from . import kicad_bridge
from .analysis import file_fingerprint
from .fab_export import not_saved

MAX_LINES = 12


class ReloadReq(BaseModel):
    confirmed: bool = False


def unsaved(path, live: str) -> list[str] | None:
    """What KiCad has and the file has not, an item a line; None if it cannot be told."""
    try:
        pro = path.with_suffix(".kicad_pro")
        return not_saved(path.read_bytes(), live.encode(), pro.read_bytes() if pro.exists() else None)
    except OSError:
        return None


def add_act_routes(app, _require) -> None:
    told: dict = {}  # path -> what the user was told would be lost

    def board(path):
        try:
            return kicad_bridge.open_board(str(path))
        except kicad_bridge.KiCadBusy:
            raise HTTPException(409, "KiCad is busy: a tool such as the router is active, or a dialog is open. Nothing was done. Ask the user to press Esc in the PCB editor, then try again") from None
        except kicad_bridge.KiCadUnavailable as e:
            raise HTTPException(503, str(e)) from None

    def run(call, what: str):
        try:
            return kicad_bridge._now(call)
        except kicad_bridge.KiCadBusy:
            raise HTTPException(409, f"KiCad is busy: a tool such as the router is active, or a dialog is open. It did not {what}. Ask the user to press Esc in the PCB editor, then try again") from None
        except kicad_bridge.KiCadUnavailable as e:
            raise HTTPException(503, f"KiCad did not {what}: {e}") from None

    @app.post("/api/kicad/save")
    def save():
        """What Ctrl+S does in KiCad."""
        path, _ = _require()
        b, before = board(path), file_fingerprint(path)["sha1"]
        run(b.save, "save")
        return {"changed": file_fingerprint(path)["sha1"] != before}

    @app.post("/api/kicad/reload")
    def reload(req: ReloadReq):
        """File > Revert in KiCad. First says what would be lost, then does it."""
        path, _ = _require()
        b = board(path)
        try:
            lost = unsaved(path, run(b.get_as_string, "hand out its board"))
        except HTTPException as e:
            if e.status_code == 409:
                raise
            lost = None
        if not req.confirmed or str(path) not in told or told[str(path)] != lost:
            again = req.confirmed and str(path) in told
            told[str(path)] = lost
            return {"needs": "confirm", "changed_since": again, "unsaved": None if lost is None else len(lost), "lines": (lost or [])[:MAX_LINES]}
        del told[str(path)]
        run(b.revert, "reload")
        return {"done": True, "lost": None if lost is None else len(lost)}
