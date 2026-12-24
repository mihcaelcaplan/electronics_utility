"""What does the tool advise behind "Confirm first ..."? A test of an idea, not part of the tool.

    python cloud/hidden_advice.py BOARDS... [--json out.json]

BOARDS are .kicad_pcb files or folders. A finding whose premise is a guess (a net's role, a loop, two grounds) shows a question in
place of its fix. A reviewer of the report therefore never reads the advice that the user gets one click later. This counts that advice
over many boards, by what it would do to the board (``emc_advisor/held.py``), and prints each text; for one board, ``report --all --held``.

Nothing is written to a board or a setup, and no fix is planned: it is the text of each check alone. The hold is not lifted, so a
finding that would rank or fold differently once its premise is confirmed is shown as it ranks now.
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def hidden(path: str) -> dict:
    from emc_advisor import analysis, held

    try:
        res = analysis.analyse(path, fixes=False)[1]
    except Exception as e:  # a board the tool refuses
        return {"board": path, "error": f"{type(e).__name__}: {e}"[:200], "rows": [], "findings": 0}
    rows = []
    for f in res["findings"]:
        if h := held.held_fix(f):
            rows.append({"id": f["id"], "check": f["check"], "title": f["title"], "nets": f["nets"][:3], "list": "notes" if f["folded"] else "main", "wait": h["waits_for"],
                         "metric": f"{f['metric_value']} {f['metric_unit']}", "shown": f["fix"], "hidden": h["fix"], "acts": h["acts"]})
    return {"board": path, "rows": rows, "findings": len(res["findings"]), "main": sum(not f["folded"] for f in res["findings"])}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("boards", nargs="+")
    ap.add_argument("--json")
    ap.add_argument("--jobs", type=int, default=4)
    a = ap.parse_args()
    paths = sorted(str(q) for p in map(Path, a.boards) for q in ([p] if p.is_file() else p.rglob("*.kicad_pcb")))
    with ProcessPoolExecutor(a.jobs) as pool:
        out = list(pool.map(hidden, paths))
    count: dict[tuple, int] = {}
    for b in out:
        if b.get("error"):
            print(f"## {b['board']}: {b['error']}")
            continue
        for r in b["rows"]:
            for k in r["acts"] or ["(no change to the board)"]:
                count[(r["check"], r["list"], k)] = count.get((r["check"], r["list"], k), 0) + 1
            print(f"{Path(b['board']).parent.name}\t{r['id']}\t{r['check']}\t{r['list']}\t{r['wait']}\t{'+'.join(r['acts']) or '-'}\t{r['title']} ({r['metric']})\t{r['hidden']}")
    ran = [b for b in out if not b.get("error")]
    held = [r for b in ran for r in b["rows"]]
    acting = [r for r in held if r["acts"]]
    print(f"\n{len(ran)} boards, {sum(b['findings'] for b in ran)} findings ({sum(b['main'] for b in ran)} in the main lists); {len(held)} held, {sum(r['list'] == 'main' for r in held)} of them in a main list; "
          f"{len(acting)} held with hidden advice that changes the board ({sum(r['list'] == 'main' for r in acting)} in a main list)")
    for (check, lst, k), n in sorted(count.items()):
        print(f"  {check:12s} {lst:5s} {k:28s} {n}")
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
