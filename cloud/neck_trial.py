"""A trial of one idea, not part of the tool: the narrowest copper on each leg of a switching stage (via_current.necks).

    python cloud/neck_trial.py OUT.jsonl BOARD.kicad_pcb [BOARD.kicad_pcb ...]

One line of JSON per board: its switching legs with the neck of each, the findings the via check makes today, and the seconds
both took. It changes no result of the tool. Board files are only read."""
import json, pathlib, sys, time, traceback

from emc_advisor import via_current
from emc_advisor.analysis import build_context
from emc_advisor.board import UnsupportedBoardFormat, load_board
from emc_advisor.project import load_setup

out = pathlib.Path(sys.argv[1])
for path in map(pathlib.Path, sys.argv[2:]):
    rec = {"board": path.stem}
    try:
        ctx = build_context(load_board(path), load_setup(path))[0]
        t = time.perf_counter()
        found = via_current.check_via_current(ctx)
        rec["via_s"] = round(time.perf_counter() - t, 2)
        rec["via"] = [{"title": f.title, "net": f.nets[0], "leg": f.extra["leg"], "at": [v["at"] for v in f.extra["vias"]]} for f in found]
        t = time.perf_counter()
        rec["necks"] = via_current.necks(ctx)
        rec["neck_s"] = round(time.perf_counter() - t, 2)
    except UnsupportedBoardFormat:
        rec["refused"] = True
    except Exception:  # one board must not end the run
        rec["failed"] = traceback.format_exc()
    with out.open("a") as fh:
        fh.write(json.dumps(rec) + "\n")
    print(path.stem, "refused" if rec.get("refused") else "FAILED" if rec.get("failed") else f"{len(rec['necks'])} legs, {rec['neck_s']} s", flush=True)
