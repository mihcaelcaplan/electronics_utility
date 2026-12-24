"""build_packs.py WORK RES: grading packs from the tool's JSON results.

Per board: every entry of the main list (the leads, at most five) with its text and fix, any fix hidden from the user (marked), and, for
those entries, a proposed ESD place and proposed connector vias as entries of their own. Shuffled per board with a fixed seed; no score,
rank, severity, confidence or list reason; no notes. Boards are dealt to graders about five each, heavy and light mixed; every fifth
board also goes to one second grader."""
import csv, json, random, sys
from pathlib import Path

work, res = Path(sys.argv[1]), Path(sys.argv[2])
rows = [r for r in csv.DictReader(open(res / "download.tsv"), delimiter="\t") if r["state"] == "read"]
meta = {r["slug"]: r for r in csv.DictReader(open(res / "boards_all.tsv"), delimiter="\t")}
rnd = random.Random(20260103)
boards = {}
for r in rows:
    slug = r["slug"]
    d = json.loads((work / "json" / f"{slug}.json").read_text())
    by_id = {f["id"]: f for f in d["findings"]}
    items = []
    for f in d["findings"]:
        if f["list"] != "main" or f["folded"]:
            continue
        x = f.get("extra") or {}
        held = x.get("held_fix") if x.get("fix_waits_for") else None
        also = [by_id[m["id"]]["title"] for m in (f.get("group") or {}).get("members", []) if m["id"] != f["id"] and m["id"] in by_id]
        items.append({"kind": "finding", "check": f["check"], "check_title": f["check_title"], "title": f["title"], "explanation": f["explanation"],
                      "measured": f"{f['metric_name']}: {f['metric_value']} {f['metric_unit']}".strip(), "assumptions": f["assumptions"], "nets": f["nets"][:8], "parts": f["refs"][:8],
                      "layers": f["layers"], "where_bbox_mm": f["bbox"], "fix_shown_to_user": f["fix"],
                      "fix_HIDDEN_from_user_until_confirmed": held["fix"] if held and held.get("fix") else None,
                      "tool_plans_a_change": bool(f.get("preview")), "shown_together_with": also})
        if e := f.get("esd_place"):
            items.append({"kind": "esd_place", "for_finding": f["title"], "part_proposed": e.get("kind"), **{k: e.get(k) for k in ("status", "connector", "lines", "text", "notes", "square", "ground_via", "ground_via_reason")}})
        if f["check"] == "io_ground" and f.get("preview"):
            for v in f["preview"].get("vias", []):
                items.append({"kind": "connector_via", "for_finding": f["title"], "via": {k: v.get(k) for k in ("at", "net", "size", "drill", "layers") if k in v}, "plan": f["preview"].get("summary", "")})
    rnd.shuffle(items)
    for i, it in enumerate(items, 1):
        it["item"] = f"{slug}/{i}"
    m = meta[slug]
    boards[slug] = {"slug": slug, "board_file": f"boards/{slug}/{r['file']}", "source_url": m["repository page"], "what_it_is": f"{m['category']}: {m['power stages or fast interfaces']}",
                    "layers": m["layers"], "built": m["built"], "entries": items}
# deal: most entries first, round the graders
order = sorted(boards, key=lambda s: (-len(boards[s]["entries"]), s))
n = 6
packs = {f"grader{k + 1}": [] for k in range(n)}
for i, s in enumerate(order):
    packs[f"grader{i % n + 1}"].append(s)
second = [packs[f"grader{k + 1}"][k % len(packs[f'grader{k + 1}'])] for k in range(n)]  # one board of each first grader, of varying weight
packs["grader7"] = second
(res / "packs").mkdir(exist_ok=True)
for g, slugs in packs.items():
    (res / "packs" / f"{g}.json").write_text(json.dumps({"grader": g, "boards": [boards[s] for s in slugs]}, indent=1))
    print(g, sum(len(boards[s]["entries"]) for s in slugs), "entries:", ", ".join(f"{s} ({len(boards[s]['entries'])})" for s in slugs))
kinds = {}
for b in boards.values():
    for it in b["entries"]:
        kinds[it["kind"]] = kinds.get(it["kind"], 0) + 1
print(kinds, "hidden fixes:", sum(bool(it.get("fix_HIDDEN_from_user_until_confirmed")) for b in boards.values() for it in b["entries"]))
