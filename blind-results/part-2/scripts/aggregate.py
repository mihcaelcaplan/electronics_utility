"""Blind round: the graders' verdicts joined to the packs. Prints the counts for REPORT.md and writes WORK/grading/all.json.

    python aggregate.py WORK
"""
import collections, json, pathlib, sys

WORK = pathlib.Path(sys.argv[1])
G = WORK / "grading"
who = json.loads((G / "who.json").read_text())
rows, missing = [], []
for name, slugs in who.items():
    pack = json.loads((G / "packs" / f"{name}.json").read_text())
    try:
        got = {(x["slug"], x["item"]): x for x in json.loads((G / "out" / f"{name}.json").read_text())}
    except FileNotFoundError:
        got = {}
    for b in pack["boards"]:
        for e in b["entries"]:
            g = got.get((b["slug"], e["item"]))
            if g is None:
                missing.append((name, b["slug"], e["item"]))
                continue
            rows.append({"grader": name, "second": name.startswith("second"), "slug": b["slug"], "item": e["item"], "kind": e["kind"], "check": e.get("check", e["kind"]),
                         "title": e.get("title") or e.get("for") or e.get("text", "")[:120], "hidden": bool(e.get("fix_hidden_until_confirmed")),
                         "verdict": str(g.get("verdict", "")).upper().strip(), "fix": str(g.get("fix_verdict") or "").lower().strip(), "hidden_fix": str(g.get("hidden_fix_verdict") or "").lower().strip(),
                         "explanation": str(g.get("explanation_ok", "")).lower(), "confidence": g.get("confidence"), "note": g.get("note", "")})
(G / "all.json").write_text(json.dumps(rows, indent=1))
first = [r for r in rows if not r["second"]]
find = [r for r in first if r["kind"] == "finding"]
n = len(find)
pct = lambda k: f"{k} of {n} ({100 * k / n:.0f} %)" if n else "-"
print("missing grades:", missing)
print("entries graded by first graders:", len(first), "of which findings", n)
v = collections.Counter(r["verdict"] for r in find)
print("verdicts:", {k: pct(c) for k, c in v.most_common()})
print("shown fix harmful:", pct(sum(r["fix"].startswith("harm") for r in find)), "| hidden fixes:", sum(r["hidden"] for r in find), "harmful hidden:", sum(r["hidden"] and r["hidden_fix"].startswith("harm") for r in find),
      "| findings with any harmful fix:", pct(sum(r["fix"].startswith("harm") or r["hidden_fix"].startswith("harm") for r in find)))
print("hidden fix verdicts:", dict(collections.Counter(r["hidden_fix"] for r in find if r["hidden"])))
print("shown fix verdicts:", dict(collections.Counter(r["fix"] for r in find)))
by = collections.defaultdict(collections.Counter)
for r in find:
    by[r["check"]][r["verdict"]] += 1
    by[r["check"]]["harmful shown"] += r["fix"].startswith("harm")
    by[r["check"]]["harmful hidden"] += r["hidden_fix"].startswith("harm")
for c, k in sorted(by.items(), key=lambda x: -sum(v for kk, v in x[1].items() if kk.isupper() or "-" in kk)):
    print(f"  {c:12}", dict(k))
print("other kinds:", {k: dict(collections.Counter(r["verdict"] for r in first if r["kind"] == k)) for k in ("esd_place", "connector_via")})
# agreement
one = {(r["slug"], r["item"]): r for r in first}
pairs = [(one[k], r) for r in rows if r["second"] and (k := (r["slug"], r["item"])) in one]
same = sum(a["verdict"] == b["verdict"] for a, b in pairs)
wrong = lambda r: r["verdict"] == "FALSE"
print(f"second grader: {len(pairs)} entries twice; same verdict {same}; same on wrong-or-not {sum(wrong(a) == wrong(b) for a, b in pairs)}; same on harmful-or-not {sum(a['fix'].startswith('harm') == b['fix'].startswith('harm') for a, b in pairs)}")
for a, b in pairs:
    print(f"   {a['slug']:22} {a['item']} {a['check']:11} {a['verdict']:10} / {b['verdict']:10} fix {a['fix'] or '-'} / {b['fix'] or '-'}")
