"""One table of everything the blind rounds graded: blind-results/cases.json.

    python cloud/blind/cases.py

Each part stored packs and grades in its own shape; this reads them all. A row is one graded entry: what the tool said (from the pack) and what
the first grader made of it, plus the second grader's verdict where there was one. Nothing here judges anything."""
import glob
import json
import os

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "blind-results")
FIRST = {1: "g[1-6]/g[1-6].json", 2: "grader-[1-6].json", 3: "grader[1-6].json", 4: "g[1-6].json"}
SECOND = {1: "g[78]/g[78].json", 2: "second-*.json", 3: "grader7.json", 4: "g7.json"}


def packs(part: int) -> dict:
    out = {}
    for f in glob.glob(os.path.join(ROOT, f"part-{part}", "packs", "*.json")):
        d = json.load(open(f))
        boards = d["boards"] if isinstance(d, dict) and "boards" in d else [d] if isinstance(d, dict) else d
        for b in boards:
            for e in b.get("entries", []):
                out[(b["slug"], str(e.get("item")))] = e
    return out


def grades(part: int, pattern: str) -> list:
    rows = []
    for f in sorted(glob.glob(os.path.join(ROOT, f"part-{part}", "graders", pattern))):
        if "missed" in f:
            continue
        for r in json.load(open(f)):
            rows.append({**r, "grader": os.path.basename(f)[:-5]})
    return rows


def main() -> None:
    cases = []
    for part in (1, 2, 3, 4):
        if not FIRST.get(part) or not os.path.isdir(os.path.join(ROOT, f"part-{part}")):
            continue
        pk = packs(part)
        second = {(r["slug"], str(r["item"])): r for r in grades(part, SECOND[part])}
        for r in grades(part, FIRST[part]):
            key = (r["slug"], str(r["item"]))
            e = pk.get(key, {})
            hidden = e.get("hidden_fix") or e.get("fix_hidden") or e.get("held_fix")
            s = second.get(key)
            cases.append({
                "part": part, "slug": r["slug"], "item": str(r["item"]), "kind": r.get("kind") or e.get("kind") or "finding",
                "check": e.get("check") or (r.get("check") if r.get("check") not in (None, "None") else None),
                "title": e.get("title") or e.get("for") or e.get("what_the_tool_says"), "nets": e.get("nets"), "refs": e.get("refs") or e.get("parts"),
                "fix_shown": e.get("fix_shown_to_user") or e.get("fix"), "hidden_fix": hidden,
                "verdict": r["verdict"], "fix_verdict": r.get("fix_verdict"), "hidden_fix_verdict": r.get("hidden_fix_verdict"),
                "explanation_ok": r.get("explanation_ok"), "confidence": r.get("confidence"), "note": r.get("note"), "grader": r["grader"],
                "second_verdict": s["verdict"] if s else None, "in_pack": bool(e),
            })
    json.dump(cases, open(os.path.join(ROOT, "cases.json"), "w"), indent=1, ensure_ascii=False)
    print(len(cases), "rows;", sum(1 for c in cases if not c["in_pack"]), "without a pack entry")


if __name__ == "__main__":
    main()
