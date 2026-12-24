"""The AI review over HTTP: /api/review for the page's first tab, /api/graded for the tab Tests.

A review runs in one thread of its own, on its own copy of the board, and writes one file beside the board: ``<board>.emc-review.json``."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel

from . import graded, illustrate, oversee
from .oversee import from_review
from .quoting import prose
from .reviewer import EFFORT, MAX_USD, MODEL, Run, ReviewFailed, Stopped, review, talk
from .signin import SignIn, in_words
from .writer import atomic_write

SENDS = "Net names, part names and values, coordinates and measurements of this board, and pictures of parts of it if it asks for one, go to Anthropic. The board file itself does not."


def store(board: Path) -> Path:
    """Where the review of a board is kept."""
    if slug := graded.slug_of(board):
        return graded.KEPT / f"{slug}.json"
    return board.with_name(board.stem + ".emc-review.json")


def kept(p: Path) -> dict:
    try:
        got = json.loads(p.read_text())
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


_writing = threading.Lock()  # the user may decide on a finding while the reviewer still draws


def keep(p: Path, change=None, /, **more) -> dict:
    """Change what is kept. ``change``: a function of what is there now, for a change that depends on it."""
    with _writing:
        was = kept(p)
        now = {**was, **(change(was) if change else {}), **more}
        p.parent.mkdir(exist_ok=True)
        atomic_write(p, json.dumps(now, indent=1, ensure_ascii=False) + "\n")
        return now


def make(path: Path, result: dict, client, run: Run, model: str = MODEL, effort: str = EFFORT, most_usd: float = MAX_USD, go_on: bool = True) -> dict:
    """One review from start to file. ``go_on``: then it also goes through the rule checks' other findings, and draws its own."""
    from .brief import explorer

    t0 = time.time()
    ex = explorer(path, result)

    def log(error: str = "") -> dict:
        return {"at": time.time(), "error": error, "turns": run.turns, "usd": None if run.usd is None else round(run.usd, 3), "asked": ex.log}

    try:
        got = review(ex, client, run, model, effort, most_usd)
    except Stopped:
        raise  # the page says that nothing is kept
    except Exception as e:
        keep(store(path), log=log(type(e).__name__))  # the last finished review stays
        raise
    out = {**got, "verdicts": from_review(got), "sha1": result["board"]["fingerprint"]["sha1"], "at": time.time(), "model": model, "effort": effort}

    def used() -> dict:
        return {"seconds": round(time.time() - t0), "turns": run.turns, "usd": None if run.usd is None else round(run.usd, 3), "tokens": dict(run.tokens),
                "questions": sum(s["kind"] == "measure" for s in run.steps), "unanswered": sum(not x.get("ok", True) for x in ex.log)}

    out |= used()
    keep(store(path), review=out, marks={}, dismissed={}, raised=[], log=log())  # what was decided belongs to the findings it was decided on
    for phase, step in (("rules", _judge), ("draw", _draw)) if go_on else ():
        run.phase = phase
        try:
            step(ex, client, run, out, model, effort, most_usd)
        except Stopped:
            out["unfinished"] = "You stopped it before it was through."
        except Exception as e:  # the review stands without it
            out["unfinished"] = f"It did not get through: {prose(e, limit=200) if isinstance(e, ReviewFailed) else in_words(e)}"
        out |= used()
        keep(store(path), review=out, log=log())
        if "unfinished" in out:
            break
    return out


def _judge(ex, client, run: Run, out: dict, model: str, effort: str, most_usd: float) -> None:
    """Its word on the findings of the rule checks that the review did not deal with."""
    said = out["verdicts"]
    if todo := oversee.left(ex, said):
        tools, done = oversee.judging(ex, run, out, todo, said)
        talk(client, run, oversee.SYSTEM, tools, oversee.told(ex, out, todo), done, "judge", model, effort, most_usd)


def _draw(ex, client, run: Run, out: dict, model: str, effort: str, most_usd: float) -> None:
    """A picture of the problem and one of the change, for each finding. What was drawn is kept also when it does not get to the end."""
    if not out["findings"]:
        return
    drawn, ended = {}, []
    tools = illustrate.tools_for(ex, out["findings"], drawn, run.step, lambda: ended.append(1))
    try:
        talk(client, run, illustrate.SYSTEM, tools, illustrate.told(out["findings"]), lambda: bool(ended), "done", model, effort, most_usd)
    finally:
        for f in out["findings"]:
            if d := drawn.get(f["id"]):
                f["drawn"] = {side: {"marks": d[side], "shapes": d["shapes"][side], "bbox": illustrate.extent(d["shapes"][side])} for side in ("problem", "fix")} | {"faults": d["faults"]}


class StartReq(BaseModel):
    consent: bool = False


class KeyReq(BaseModel):
    key: str


class MarkReq(BaseModel):
    slug: str
    finding: str
    verdict: str = ""  # act | minor | wrong | "" to take it back
    covers: list[int] = []


class SayReq(BaseModel):
    """dismiss | restore: a finding of the review; raise | lower: one of the rule checks that Claude would skip, back up or down again."""

    action: Literal["dismiss", "restore", "raise", "lower"]
    id: str
    reason: str = ""


def add_routes(app, the_state, _require, signin: SignIn | None = None) -> None:
    signin = signin or SignIn()
    now: dict = {"run": None, "path": None, "error": "", "failed": None, "since": 0.0}
    lock = threading.Lock()

    @app.get("/api/review")
    def get():
        """Everything the page shows about the review of the open board."""
        path, result = _require()
        got, run = kept(store(path)), now["run"]
        last = got.get("review")
        if last and "verdicts" not in last:  # made before it went through the whole list
            last["verdicts"] = from_review(last)
        return {"signin": signin.state(), "consent": bool(got.get("consent")), "sends": SENDS, "review": last, "dismissed": got.get("dismissed", {}), "raised": got.get("raised", []), "stale": bool(last) and last["sha1"] != result["board"]["fingerprint"]["sha1"],
                "error": now["error"] if now["failed"] == path else "", "limit_usd": MAX_USD,
                "running": run and {"here": now["path"] == path, "board": now["path"].stem, "since": now["since"], "turns": run.turns, "usd": run.usd, "phase": run.phase, "steps": run.steps[-40:], "stopping": run.stop}}

    @app.post("/api/review/start")
    def start(req: StartReq):
        path, result = _require()
        if not signin.state()["ready"]:
            raise HTTPException(409, "Sign in to Claude first")
        file = store(path)
        if not kept(file).get("consent"):
            if not req.consent:
                raise HTTPException(409, "Say first that this board's data may go to Anthropic")
            keep(file, consent=True)
        with lock:
            if now["run"]:
                raise HTTPException(409, f"A review of {now['path'].stem} is running already")
            run = Run()
            now.update(run=run, path=path, error="", failed=None, since=time.time())

        def work() -> None:
            error = ""
            try:
                make(path, result, signin.client(), run)
            except Stopped:
                error = "You stopped the review. Nothing was kept of it."
            except (ReviewFailed, ValueError) as e:
                error = prose(e, limit=400)
            except Exception as e:  # the SDK's errors, and ours
                error = in_words(e)
            with lock:
                now.update(run=None, error=error, failed=path if error else None)

        threading.Thread(target=work, daemon=True).start()
        return {"started": True}

    @app.post("/api/review/stop")
    def stop():
        if now["run"]:
            now["run"].stop = True
        return {"stopping": bool(now["run"])}

    @app.post("/api/review/decide")
    def decide_on(req: SayReq):
        """What the user makes of the review. It is kept with it, and ends with it: another review has other findings."""
        path, _ = _require()
        reason = req.reason.strip()

        def change(was: dict) -> dict:
            r, gone, up = {"verdicts": from_review(was["review"]), **was["review"]} if was.get("review") else {}, dict(was.get("dismissed", {})), [x for x in was.get("raised", []) if x != req.id]
            if req.id not in ({f["id"] for f in r.get("findings", [])} if req.action in ("dismiss", "restore") else r.get("verdicts", {})):
                raise HTTPException(404, "the review has no such finding")
            gone.pop(req.id, None)
            if req.action == "dismiss":
                if not reason:
                    raise HTTPException(422, "say in a few words why")
                gone[req.id] = {"reason": reason[:500], "at": time.time()}
            return {"dismissed": gone} if req.action in ("dismiss", "restore") else {"raised": up + [req.id] * (req.action == "raise")}

        now_ = keep(store(path), change)
        return {"dismissed": now_.get("dismissed", {}), "raised": now_.get("raised", [])}

    @app.post("/api/review/signin")
    def sign_in():
        try:
            signin.start()
        except (ValueError, OSError) as e:
            raise HTTPException(409, str(e))
        return signin.state()

    @app.post("/api/review/key")
    def key(req: KeyReq):
        try:
            signin.paste(req.key)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return signin.state()

    @app.get("/api/graded")
    def graded_boards():
        got = graded.view(kept)
        return got | {"open": graded.slug_of(the_state().path)}

    @app.get("/api/graded/{slug}")
    def graded_board(slug: str):
        got = graded.of(slug)
        if not got["graded"] and not got["own"]:
            raise HTTPException(404, "that board was not graded")
        mine = kept(graded.KEPT / f"{slug}.json")
        return got | {"review": mine.get("review"), "marks": mine.get("marks", {})}

    @app.post("/api/graded/mark")
    def mark(req: MarkReq):
        got = graded.of(req.slug)
        file = graded.KEPT / f"{req.slug}.json"
        if not (got["graded"] or got["own"]) or req.finding not in {f["id"] for f in (kept(file).get("review") or {}).get("findings", [])}:
            raise HTTPException(404, "there is no such finding of the AI review")
        if req.verdict not in ("", "act", "minor", "wrong") or not set(req.covers) <= {r["n"] for r in got["own"]}:
            raise HTTPException(422, "not a mark")
        marks = {**kept(file).get("marks", {}), req.finding: {"verdict": req.verdict, "covers": req.covers}}
        return {"marks": keep(file, marks=marks)["marks"]}
