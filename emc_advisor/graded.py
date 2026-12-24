"""The boards of the blind rounds, for the page's tab Tests: what the graders said, beside what the AI review says, and your own marks.

Only in a checkout that has ``blind-results/``. The boards lie outside the repository, where ``cloud/blind/replay.py`` fetches them; reviews
and marks are kept in ``review-results/``, one file per board. A mark is a person's judgement: nothing here grades by itself."""

from __future__ import annotations

import json
import os
import re
import tempfile
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEPT = ROOT / "review-results"
_REF = re.compile(r"\b[A-Z]{1,4}\d{1,4}\b")


def cache() -> Path:
    return Path(os.environ.get("EMC_GRADED_BOARDS") or Path(tempfile.gettempdir()) / "emc-blind-boards").resolve()


@lru_cache(maxsize=1)
def rows() -> tuple[dict[str, list], dict[str, list]]:
    """({slug: graded findings}, {slug: problems the graders found themselves}); both empty without the results."""
    cases, own = {}, {}
    try:
        for r in json.loads((ROOT / "blind-results/cases.json").read_text()):
            if r["kind"] == "finding":
                cases.setdefault(r["slug"], []).append({k: r[k] for k in ("item", "check", "title", "nets", "refs", "fix_shown", "verdict", "fix_verdict", "explanation_ok", "note", "second_verdict")})
        for i, r in enumerate(json.loads((ROOT / "blind-results/missed.json").read_text())):
            if r["importance"]:
                own.setdefault(r["slug"], []).append({"n": i, "problem": r["problem"], "where": r["where"], "measured": r["measured"], "importance": r["importance"], "covered_by": r["covered_by"],
                                                      "refs": sorted(set(_REF.findall(f"{r['problem']} {r['where']} {r['measured']}")))})
    except (OSError, ValueError, KeyError):
        return {}, {}
    return cases, own


def slug_of(board: Path | None) -> str:
    """The graded board this file is; "" for any other."""
    if board is None:
        return ""
    p = Path(board).resolve()
    slug = p.parent.name if p.parent.parent == cache() else ""
    return slug if slug in rows()[0] or slug in rows()[1] else ""


def file_of(slug: str) -> Path | None:
    there = [p for p in sorted((cache() / slug).glob("*.kicad_pcb")) if not p.stem.endswith("-emc")]
    return there[0] if there else None


def view(kept) -> dict:
    """Every board in one row each. ``kept``: reads what is stored about a board file."""
    cases, own = rows()
    out = []
    for slug in sorted(set(cases) | set(own)):
        f, got = file_of(slug), kept(KEPT / f"{slug}.json")
        found, marks = (got.get("review") or {}).get("findings", []), got.get("marks", {})
        verdicts = [r["verdict"] for r in cases.get(slug, [])]
        must = [r for r in own.get(slug, []) if r["importance"] == "must-fix"]
        hit = {n for m in marks.values() for n in m.get("covers", [])}
        out.append({"slug": slug, "path": str(f) if f else "", "reviewed": "review" in got, "ai": len(found), "marked": sum(1 for x in found if marks.get(x["id"], {}).get("verdict")),
                    "ai_act": sum(marks.get(x["id"], {}).get("verdict") == "act" for x in found), "ai_wrong": sum(marks.get(x["id"], {}).get("verdict") == "wrong" for x in found),
                    "ai_must": sum(r["n"] in hit for r in must), "must": len(must), "tool_must": sum(bool(r["covered_by"]) for r in must),
                    "tool": len(verdicts), "tool_act": verdicts.count("TRUE-ACT"), "tool_wrong": verdicts.count("FALSE")})
    return {"boards": out, "folder": str(cache())}


def of(slug: str) -> dict:
    cases, own = rows()
    return {"slug": slug, "graded": cases.get(slug, []), "own": own.get(slug, [])}
