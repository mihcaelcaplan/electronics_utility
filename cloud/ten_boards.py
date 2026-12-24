"""ten_boards.py SWEEP.py FOLDER_OR_LIST [JOBS]: wall time for ten boards, every n-th by size (every eleventh of about 114), three times each:
(a) read from the files and analysed, nothing kept; (b) each further setting, with the boards in memory: five settings at once, by the difference."""
import json, statistics, subprocess, sys, tempfile
from pathlib import Path
src = Path(sys.argv[2]); jobs = sys.argv[3] if len(sys.argv) > 3 else "4"
ps = sorted(src.rglob("*.kicad_pcb") if src.is_dir() else map(Path, src.read_text().split()), key=lambda p: (p.stat().st_size, str(p)))
n = max(1, len(ps) // 10); ten = ps[n // 2::n][:10]
SETS = ["checks.RETURN_VIA_MM=2.5", "checks.EDGE_MM=3.0", "fixes.STITCH_MAX_MM=8.0", "findings.SMALL_VOID_MM2=30.0", "roles.SHUNT_OHM=1.0"]
with tempfile.TemporaryDirectory() as d:
    d = Path(d); (d / "ten.txt").write_text("\n".join(map(str, ten)))
    def run(sets):
        for f in (d / "keep").glob("*.board"): f.unlink()
        r = subprocess.run([sys.executable, sys.argv[1], str(d / "ten.txt"), "--jobs", jobs, "--keep", str(d / "keep"), "--json", str(d / "o.json"), *(x for s in sets for x in ("--set", s))], capture_output=True, text=True)
        o = json.loads((d / "o.json").read_text()); assert not any("error" in x for x in [*o["boards"].values(), *(x for v in o["settings"].values() for x in v.values())]), r.stdout[-600:]
        return o
    run(SETS)  # follows the code once; kept for this state of the source
    a = [run([]) for _ in range(3)]; b = [run(SETS) for _ in range(3)]
wa, wb = statistics.median(o["wall_s"] for o in a), statistics.median(o["wall_s"] for o in b)
print(f"{len(ps)} boards to choose from, {jobs} processes")
print(f"(a) fresh from the files, start of the processes included: {wa:.1f} s  {[round(o['wall_s'], 1) for o in a]}")
print(f"(b) each further setting: {(wb - wa) / len(SETS):.1f} s  (all five with the reading {wb:.1f} s, {[round(o['wall_s'], 1) for o in b]})")
for p in ten[::-1]:
    x = a[-1]["boards"][str(p.resolve())]
    print(f"  {p.name[:40]:40} {p.stat().st_size / 1e6:5.1f} MB ", f"read {x['read_s']:.1f} s, analysed {x['cpu_s'] - x['read_s']:.1f} s CPU; settings " + " ".join(f"{b[-1]['settings'][s][str(p.resolve())]['cpu_s']:.1f}" for s in SETS) if "cpu_s" in x else "refused")
