"""The sweep (cloud/sweep.py) tells whoever tunes a limit what it would change. A wrong "nothing changes" is worse than a slow answer."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from boards import CLOCK_ROLES, clock_board, half_bridge

HOME = Path(__file__).resolve().parent.parent
ASK = """import json, sys
from emc_advisor.analysis import analyse
print(json.dumps([[f["id"], {k: v for k, v in f.items() if k != "place"}] for f in analyse(sys.argv[1], fixes=False)[1]["findings"]]))"""


def test_a_sweep_says_what_an_edited_source_would_and_a_refused_board_stops_nothing(tmp_path):
    """One limit that decides whether a finding is there, and one that another module imports by name and that a remembered shape depends on."""
    def fresh(home, board):
        r = subprocess.run([sys.executable, "-c", ASK, str(board)], cwd=home, env={**os.environ, "PYTHONPATH": str(home)}, capture_output=True, text=True, check=True)
        return dict(json.loads(r.stdout))

    boards = [clock_board().save(tmp_path / "a", roles=CLOCK_ROLES), half_bridge().save(tmp_path / "b")]
    old = tmp_path / "c" / "old.kicad_pcb"
    old.parent.mkdir()
    old.write_text("(kicad_pcb (version 20171130) (host pcbnew 5.1.0) " + "(net 0 \"\") " * 9000 + ")")  # the largest, so it is read first
    limits = {"loops.LOCAL_CAP_MM=1.0": ("loops", "LOCAL_CAP_MM", "1.0"), "fixes.STITCH_MAX_MM=2.0": ("fixes", "STITCH_MAX_MM", "2.0")}
    out = tmp_path / "out.json"
    r = subprocess.run([sys.executable, HOME / "cloud" / "sweep.py", old, *boards, "--jobs", "2", "--check", "--keep", tmp_path / "keep", "--json", out, *(x for s in limits for x in ("--set", s))],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    said = json.loads(out.read_text())
    assert "refused" in said["boards"][str(old.resolve())] and "nothing here was checked by KiCad" in r.stdout
    for text, (module, name, value) in limits.items():
        home = tmp_path / name
        shutil.copytree(HOME / "emc_advisor", home / "emc_advisor", ignore=shutil.ignore_patterns("__pycache__"))
        file = home / "emc_advisor" / f"{module}.py"
        file.write_text(re.sub(rf"(?m)^{name} = [^#\n]*", f"{name} = {value}  ", file.read_text(), count=1))
        differ = []
        for board in boards:
            was, now = fresh(HOME, board), fresh(home, board)
            told = {c["id"]: c["change"] for c in said["settings"][text][str(board.resolve())]["changes"]}
            assert {i for i, c in told.items() if c == "gone"} == was.keys() - now.keys()
            assert {i for i, c in told.items() if c == "new"} == now.keys() - was.keys()
            assert {i for i in was.keys() & now.keys() if was[i] != now[i]} == {i for i, c in told.items() if c not in ("new", "gone")}
            differ.append(was != now)
        assert any(differ)


LOSE = """import multiprocessing, os, signal, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import sweep
if __name__ == "__main__":
    keep, boards, names = Path(sys.argv[2]), [Path(p) for p in sys.argv[3:]], ["loops.LOCAL_CAP_MM=1.0", "checks.EDGE_MM=8.0"]
    told = lambda o: ({p: b.get("sha", b) for p, b in o["boards"].items()}, {s: {p: r.get("sha", r) for p, r in rs.items()} for s, rs in o["settings"].items()})
    want = told(sweep.sweep(boards, names, keep, 2, lambda x: None))
    for f in keep.glob("*.board"):
        f.write_bytes(f.read_bytes()[:999])
    assert told(sweep.sweep(boards, names, keep, 2, lambda x: None)) == want, "a kept board that was cut short"
    class Dying(sweep._Hand):
        made = 0
        def __init__(self, *a):
            super().__init__(*a)
            Dying.made += 1
            if Dying.made == 1:  # it dies before it has anything to do
                os.kill(self.process.pid, signal.SIGKILL)
                self.process.join()
    sweep._Hand = Dying
    assert told(sweep.sweep(boards, names, keep, 2, lambda x: None)) == want and Dying.made > 2, "a process that died idle"
"""


def test_a_spoilt_memory_or_a_process_that_dies_idle_costs_nothing(tmp_path):
    boards = [clock_board().save(tmp_path / "a", roles=CLOCK_ROLES), half_bridge().save(tmp_path / "b")]
    script = tmp_path / "lose.py"
    script.write_text(LOSE)
    r = subprocess.run([sys.executable, script, HOME / "cloud", tmp_path / "keep", *boards], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
