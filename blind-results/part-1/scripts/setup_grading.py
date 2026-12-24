"""A folder per grader with nothing in it but the brief, the packs of its boards and those boards' files. Six graders share the 29 boards,
about five each, evenly by number of entries; two more grade six of the boards (about one in five) a second time, independently.

    python3 -I setup_grading.py WORK"""
import csv, json, pathlib, random, shutil, sys

S = pathlib.Path(sys.argv[1])
G = S / "grading"
rows = [r for r in csv.DictReader(open(S / "packs/counts.tsv"), delimiter="\t")]
n = {r["slug"]: int(r["findings"]) + int(r["esd_places"]) + int(r["connector_vias"]) for r in rows}
order = sorted(n, key=lambda s: (-n[s], s))
groups = {f"g{k + 1}": [] for k in range(6)}
for i, s in enumerate(order):  # back and forth, so that each gets heavy and light boards
    k = i % 12
    groups[f"g{(k if k < 6 else 11 - k) + 1}"].append(s)
rng = random.Random(4711)
with_entries, without = [s for s in order if n[s]], [s for s in order if not n[s]]
again = rng.sample(with_entries, 5) + rng.sample(without, 1)
groups["g7"], groups["g8"] = again[0::2], again[1::2]
brief = (S / "scripts/grader_brief.md").read_text()
never = {r["slug"]: r["built"] for r in csv.DictReader(open(S / "tool/cloud/blind/boards.tsv"), delimiter="\t")}
for name, slugs in groups.items():
    d = G / name
    shutil.rmtree(d, ignore_errors=True)
    (d / "out").mkdir(parents=True)
    (d / "pack").mkdir()
    for s in slugs:
        shutil.copy(S / "packs" / f"{s}.json", d / "pack" / f"{s}.json")
        shutil.copytree(S / "boards" / s, d / "boards" / s)
    (d / "env.sh").write_text('export PY=/tmp/blind/tool/.venv/bin/python PATH="/tmp/kcbin:$PATH" TMPDIR=/tmp KICAD_CONFIG_HOME=/tmp/kchome/.config/kicad\n')
    built = "\n".join(f"- {s}: built? {never[s]}" for s in slugs)
    (d / "BRIEF.md").write_text(brief.replace("<S>", str(d)).replace("<NAME>", name).replace("<BOARDS>", "\n".join(f"- {s}" for s in slugs)).replace("<BUILT>", built))
(G / "assignment.json").write_text(json.dumps(groups, indent=1))
print(json.dumps({k: [(s, n[s]) for s in v] for k, v in groups.items()}, indent=0))
