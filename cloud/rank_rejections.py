"""What KiCad rejected of the advisor's proposals, ranked by kind: each is a rule that KiCad knows and the planner did not.

    python cloud/rank_rejections.py OUT      OUT: the folder of a run of check_boards.py with --rejections

Per kind of error: the proposals rejected for it, the boards, how the fault was found (named by KiCad, guessed from what is near, or
searched for with more runs), the rounds that would not have been needed had the planner known that kind alone, and how far off the
limit they were. A round is one check of everything offered; one more follows whenever something was rejected."""
import collections, json, pathlib, re, statistics, sys

out = pathlib.Path(sys.argv[1])
boards = [json.loads(f.read_text()) for f in sorted(out.glob("*.json"))]
logged = [b for b in boards if "rounds" in b]
kinds = collections.defaultdict(lambda: {"n": 0, "boards": set(), "blame": collections.Counter(), "only": 0, "short": [], "what": collections.Counter(), "eg": ""})
rounds = extra = seconds = wasted = 0
for b in logged:
    rounds += len(b["rounds"])
    for r in b["rounds"]:
        seconds += r["seconds"]
        if not r["rejected"]:
            continue
        extra += 1
        wasted += r["seconds"]
        here = set()
        for x in r["rejected"]:
            for e in x["errors"] or ["(no error text)"]:
                kind = e.split(":")[0]
                k = kinds[kind]
                k["n"] += 1
                k["boards"].add(b["slug"])
                k["blame"][x["blame"]] += 1
                k["what"][x["what"]] += 1
                k["eg"] = k["eg"] or f'{b["slug"]}: {e[:150]}'
                here.add(kind)
                if m := re.search(r"(?:clearance|width|distance|diameter|creepage) (-?[\d.]+) mm; actual:? (-?[\d.]+) ?mm", e):
                    k["short"].append(float(m[1]) - float(m[2]))
        if len(here) == 1:
            kinds[here.pop()]["only"] += 1
print(f"{len(logged)} boards with a log of {len(boards)}; {rounds} rounds, {extra} of them rejected something ({wasted:.0f} of {seconds:.0f} s of checking)")
print(f"{'kind':28}{'rejected':>9}{'boards':>7}{'rounds for it alone':>21}  {'named/guessed/searched':24}{'median short of limit':>22}")
for kind, k in sorted(kinds.items(), key=lambda x: -x[1]["n"]):
    short = f'{statistics.median(k["short"]):.3f} mm of {len(k["short"])}' if k["short"] else "-"
    print(f'{kind:28}{k["n"]:>9}{len(k["boards"]):>7}{k["only"]:>21}  {"/".join(str(k["blame"][w]) for w in ("named", "guessed", "searched")):24}{short:>22}')
    print(f'    {dict(k["what"])}  e.g. {k["eg"]}')
