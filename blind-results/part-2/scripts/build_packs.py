"""Blind round: the grading packs. One JSON per grader with its boards; per board every entry of the main list (at most five) with
its text, its fix and the fix it hides until a premise is confirmed (marked hidden), plus proposed ESD places and connector vias.
Shuffled per board; no score, rank, severity, confidence or note. A second grader gets about one board in five again.

    python build_packs.py LIST.tsv WORK
"""
import csv, json, pathlib, random, sys

LIST, WORK = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
listed = {r["slug"]: r for r in csv.DictReader(open(LIST), delimiter="\t")}
recs = [r for r in csv.DictReader(open(WORK / "download.tsv"), delimiter="\t") if not r["skipped"]]
rng = random.Random(20261224)


def entries(slug):
    d = json.loads((WORK / "reports" / f"{slug}.json").read_text())
    by_id = {f["id"]: f for f in d["findings"]}
    out = []
    for i in d["lists"]["main"][: d["lists"]["main_max"]]:
        f = by_id[i]
        x = f.get("extra") or {}
        held = x.get("held_fix") if x.get("fix_waits_for") else None
        out.append({"kind": "finding", "check": f["check"], "title": f["title"], "text": f["explanation"], "fix_shown_to_user": f["fix"],
                    "fix_hidden_until_confirmed": held["fix"] if held and held.get("fix") else None,
                    "measured": f"{f['metric_name']}: {f['metric_value']} {f['metric_unit']}", "nets": f["nets"], "parts": f["refs"], "layers": f["layers"], "area_mm": f.get("bbox")})
    for f in d["findings"]:
        e = f.get("esd_place")
        if e and e.get("status") == "found":
            out.append({"kind": "esd_place", "connector": e["connector"], "lines": e["lines"], "part": e["kind"], "text": e["text"], "notes": e["notes"], "square_mm": e.get("square"), "ground_via": e.get("ground_via")})
        p = f.get("preview")
        if p and p.get("kind") == "io_ground":
            for v in p["vias"]:
                out.append({"kind": "connector_via", "for": f["title"], "via_at_mm": v["at"], "net": v["net"], "size_mm": v["size"], "drill_mm": v["drill"], "joins_layers": v["connects"], "note": v.get("note", ""),
                            "track_to_it": [t for t in p.get("tracks", []) if list(t["end"]) == list(v["at"]) or list(t["start"]) == list(v["at"])], "what_the_tool_says": p["summary"]})
    rng.shuffle(out)
    for n, e in enumerate(out, 1):
        e["item"] = n
    return out


boards = []
for r in recs:
    l = listed[r["slug"]]
    boards.append({"slug": r["slug"], "board_file": str(WORK / "boards" / r["slug"] / r["file"]), "source_url": l["repository page"], "layers": l["layers"], "kicad_file_version": r["version"],
                   "what_it_is": f"{l['category']}: {l['power stages or fast interfaces']}", "built": l["built"], "entries": entries(r["slug"])})
# graders of about five boards, evened out by the number of entries
boards.sort(key=lambda b: -len(b["entries"]))
n = round(len(boards) / 5)
groups = [[] for _ in range(n)]
for b in boards:
    min(groups, key=lambda g: (len(g) >= 5, sum(len(x["entries"]) for x in g), len(g))).append(b)
first = {b["slug"]: k for k, g in enumerate(groups) for b in g}
again = rng.sample([b for b in boards if b["entries"]], round(len(boards) / 5))
seconds = [again[0::2], again[1::2]]
out = WORK / "grading" / "packs"
out.mkdir(parents=True, exist_ok=True)
names = {}
for k, g in enumerate(groups):
    names[f"grader-{k + 1}"] = g
for k, g in enumerate(seconds):
    names[f"second-{k + 1}"] = g
for name, g in names.items():
    rng.shuffle(g)
    (out / f"{name}.json").write_text(json.dumps({"grader": name, "boards": g}, indent=1))
    print(name, len(g), "boards,", sum(len(b["entries"]) for b in g), "entries:", ", ".join(f"{b['slug']} ({len(b['entries'])})" for b in g))
(WORK / "grading" / "who.json").write_text(json.dumps({name: [b["slug"] for b in g] for name, g in names.items()}, indent=1))
