"""packs.py: grading packs from the tool's JSON results. Per board every main-list entry, proposed ESD places and connector vias;
shuffled; no score, rank, severity, confidence, list reason or notes. Also the grader folders with their boards and brief."""
import csv, json, pathlib, random, shutil
W = pathlib.Path("/tmp/blind4"); T = "/tmp/claude-0/s/655830748225/scratchpad/tool"
rows = {r["slug"]: r for r in csv.DictReader(open(T + "/cloud/blind/boards.tsv"), delimiter="\t")}
slugs = [r["slug"] for r in csv.DictReader(open(W / "download.tsv"), delimiter="\t")]
rng = random.Random(4)
def held(f):
    x = f.get("extra") or {}; k = x.get("held_fix")
    return k["fix"] if x.get("fix_waits_for") and k and k.get("fix") else None
items = {}
for s in slugs:
    d = json.load(open(W / "json" / f"{s}.json")); out = []
    by_id = {f["id"]: f for f in d["findings"]}
    for f in d["findings"]:
        if f["list"] == "main" and not f["merged_into"]:
            it = {"kind": "finding", "check": f["check"], "title": f["title"], "explanation": f["explanation"], "fix_shown_to_user": f["fix"],
                  "metric": f"{f['metric_name']}: {f['metric_value']} {f['metric_unit']}".strip(), "nets": f["nets"][:8], "parts": f["refs"][:12], "layers": f["layers"], "bbox_mm": f["bbox"],
                  "assumptions": f["assumptions"]}
            if h := held(f):
                it["fix_HIDDEN_until_user_confirms"] = h
                it["hidden_waits_for"] = f["extra"]["fix_waits_for"].get("kind", "")
            members = [m["title"] for m in (f.get("group") or {}).get("members", []) if m["id"] != f["id"]]
            if members: it["same_fault_also"] = members
            out.append(it)
        if (e := f.get("esd_place")) and e.get("status") == "found":
            out.append({"kind": "esd_place", "connector": e["connector"], "lines": e["lines"], "part_kind": e["kind"], "text": e["text"], "notes": e["notes"], "square": e["square"],
                        "ground_via": e.get("ground_via"), "package": e.get("package"), "fit": e.get("fit")})
        if f["check"] == "io_ground" and f.get("preview"):
            for v in f["preview"].get("vias") or []:
                out.append({"kind": "connector_via", "for": f["title"], "via": {k: v[k] for k in ("at", "size", "drill", "net", "layers")}, "plan": f["preview"]["summary"],
                            "tracks_added": [{k: t[k] for k in ("start", "end", "width", "layer")} for t in f["preview"].get("tracks") or []]})
    rng.shuffle(out)
    for n, it in enumerate(out, 1): it["item"] = f"{s}#{n}"
    items[s] = out
order = sorted(slugs, key=lambda s: -len(items[s]))
graders = [[] for _ in range(6)]
for s in order:  # the board goes to the grader with the fewest items so far, among those with the fewest boards
    g = min(graders, key=lambda g: (len(g) >= 5, sum(len(items[x]) for x in g), len(g)))
    g.append(s)
second = [rng.choice(g) for g in graders]
graders.append(second)
brief = open(W / "scripts" / "brief_template.md").read()
plan = {}
for n, g in enumerate(graders, 1):
    S = W / "grading" / f"g{n}"
    shutil.rmtree(S, ignore_errors=True)
    (S / "out").mkdir(parents=True); (S / "scripts").mkdir(); (S / "boards").mkdir()
    pack = []
    for s in g:
        shutil.copytree(W / "boards" / s, S / "boards" / s)
        pcb = next((S / "boards" / s).glob("*.kicad_pcb"))
        r = rows[s]
        pack.append({"slug": s, "board_file": str(pcb), "source_url": r["repository page"], "what_it_is": r["category"] + ": " + r["power stages or fast interfaces"], "layers": r["layers"],
                     "built": r["built"], "entries": items[s]})
    rng.shuffle(pack)
    (S / "pack.json").write_text(json.dumps(pack, indent=1))
    (S / "scripts" / "env_r1.sh").write_text(f'export PY={T}/.venv/bin/python PATH="/tmp/kcbin:$PATH" TMPDIR=/tmp KICAD_CONFIG_HOME=/tmp/kchome/.config/kicad\n')
    (S / "brief.md").write_text(brief.replace("<S>", str(S)).replace("<NAME>", f"g{n}"))
    plan[f"g{n}"] = {"boards": g, "items": sum(len(items[s]) for s in g)}
(W / "packs" / "plan.json").write_text(json.dumps({"graders": plan, "second_grader": "g7", "items_per_board": {s: len(items[s]) for s in slugs}}, indent=1))
for n in range(1, 8): shutil.copy(W / "grading" / f"g{n}" / "pack.json", W / "packs" / f"g{n}.json")
print(json.dumps(plan, indent=0)); print("items", sum(len(v) for v in items.values()), {k: sum(1 for v in items.values() for i in v if i["kind"] == k) for k in ("finding", "esd_place", "connector_via")})
