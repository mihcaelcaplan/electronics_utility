"""Grading packs from the tool's JSON reports: per board, every entry of the main list (at most five) with its text, its fix and the fix it hides
until confirmed (marked hidden), the places it proposes for ESD parts, and each ground via it proposes at a connector. Shuffled; no score, rank,
severity or confidence, no notes list, nothing of any grader.

    python build_packs.py WORK"""
import csv, json, pathlib, random, sys

from emc_advisor import held  # the tool's own reading of the fix a finding hides

S = pathlib.Path(sys.argv[1])
out = S / "packs"
out.mkdir(exist_ok=True)
KEEP = ("check", "title", "explanation", "metric_name", "metric_value", "metric_unit", "threshold", "nets", "refs", "layers", "bbox", "subject", "assumptions")
rng = random.Random(20261224)
src = {r["slug"]: r for r in csv.DictReader(open(S / "tool/cloud/blind/boards.tsv"), delimiter="\t")}
count = []
for r in csv.DictReader(open(S / "download.tsv"), delimiter="\t"):
    if r["state"] != "fetched":
        continue
    slug = r["slug"]
    d = json.loads((S / "results/reports" / f"{slug}.json").read_text())
    by_id = {f["id"]: f for f in d["findings"]}
    items = []
    for fid in d["lists"]["main"]:
        f = by_id[fid]
        e = {"kind": "finding", "item": fid, **{k: f.get(k) for k in KEEP}, "fix_shown_to_user": f["fix"], "fix_kind": f["fix_kind"]}
        if h := held.held_fix(f):
            e["hidden_fix"] = {"HIDDEN": "the user sees this only after confirming the premise; judge it as well: would it help, do nothing or harm if confirmed and followed",
                               "waits_for": h["waits_for"], "text": h["fix"], "would": h["acts"]}
        g = f.get("group") or {}
        if len(g.get("members", [])) > 1:
            e["shown_as_one_entry"] = {"title": g["title"], "note": g.get("note", ""),
                                       "members": [{k: m.get(k) for k in ("name", "title", "metric_name", "metric_value", "metric_unit")} for m in g["members"]]}
        if p := f.get("preview"):
            e["proposed_change"] = {"kind": p["kind"], "summary": p["summary"], "vias": [{k: v[k] for k in ("at", "size", "drill", "net")} for v in p["vias"]],
                                    "tracks": [{k: t[k] for k in ("start", "end", "width", "layer", "net")} for t in p.get("tracks", [])],
                                    "pour_changes": [{"label": v.get("label"), "note": v.get("note"), "layers": sorted({x["layer"] for x in v["edits"]})} for v in p.get("variants", [])],
                                    "metric": [p.get("metric_name"), p.get("before"), p.get("after"), p.get("unit")],
                                    "not_placed": [{"at": u.get("at"), "reason": u.get("reason")} for u in p.get("unplaced", [])][:12]}
        items.append(e)
    for f in d["findings"]:
        e = f.get("esd_place")
        if e and e.get("square"):
            items.append({"kind": "esd_place", "item": "esd-" + f["id"], "connector": e["connector"], "lines": e["lines"], "part": e["kind"], "text": e["text"], "notes": e["notes"],
                          "square": e["square"], "ground_via": e.get("ground_via"), "ground_via_reason": e.get("ground_via_reason"), "status": e["status"]})
        p = f.get("preview")
        if p and p["kind"] == "io_ground":
            for n, v in enumerate(p["vias"]):
                items.append({"kind": "connector_via", "item": f"via-{f['id']}-{n}", "for": f["title"], "refs": f["refs"], "at": v["at"], "size": v["size"], "drill": v["drill"], "net": v["net"],
                              "lands_in": v.get("connects"), "summary": p["summary"], "tracks": [{k: t[k] for k in ("start", "end", "width", "layer", "net")} for t in p.get("tracks", [])],
                              "pour_changes": [{"label": x.get("label"), "note": x.get("note")} for x in p.get("variants", [])]})
    rng.shuffle(items)
    b = src[slug]
    pack = {"slug": slug, "board_file": r["file"], "source_url": b["repository page"], "layers": b["layers"], "what_it_is": b["category"] + ": " + b["power stages or fast interfaces"],
            "built": b["built"], "entries": items}
    (out / f"{slug}.json").write_text(json.dumps(pack, indent=1))
    count.append((slug, sum(i["kind"] == "finding" for i in items), sum("hidden_fix" in i for i in items), sum(i["kind"] == "esd_place" for i in items), sum(i["kind"] == "connector_via" for i in items)))
with open(out / "counts.tsv", "w") as f:
    f.write("slug\tfindings\twith_hidden_fix\tesd_places\tconnector_vias\n" + "".join("\t".join(map(str, c)) + "\n" for c in count))
print(*count, sep="\n")
print("total", [sum(c[i] for c in count) for i in range(1, 5)])
