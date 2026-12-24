"""The graders' verdicts put together: shares per verdict and per check, harmful fixes shown and hidden, the wrong and harmful ones in one table,
what the graders found that no finding covered, and how often two graders of the same board agree. Changes no verdict.

    python3 -I aggregate.py WORK > summary.md"""
import collections, json, pathlib, sys

S = pathlib.Path(sys.argv[1])
G = S / "grading"
groups = json.loads((G / "assignment.json").read_text())
packs = {p.stem: json.loads(p.read_text()) for p in (S / "packs").glob("*.json")}
entry = {(s, e["item"]): e for s, p in packs.items() for e in p["entries"]}
first, second, missed, absent = {}, {}, [], []
for name, slugs in groups.items():
    f = G / name / "out" / f"{name}.json"
    rows = json.loads(f.read_text()) if f.exists() else []
    got = {(r.get("slug"), r.get("item")): r for r in rows}
    for s in slugs:
        for e in packs[s]["entries"]:
            r = got.get((s, e["item"]))
            if r is None:
                absent.append((name, s, e["item"]))
            else:
                (first if name in ("g1", "g2", "g3", "g4", "g5", "g6") else second)[s, e["item"]] = {**r, "grader": name}
    m = G / name / "out" / f"{name}_missed.json"
    if m.exists():
        missed += [{**x, "grader": name} for x in json.loads(m.read_text())]
norm = lambda v: str(v or "").strip().upper().replace("_", "-")  # noqa: E731
low = lambda v: str(v or "").strip().lower()  # noqa: E731
F = {k: r for k, r in first.items() if entry[k]["kind"] == "finding"}
n = len(F)
pc = lambda a, b: f"{a} of {b} ({100 * a / b:.0f} %)" if b else "0 of 0"  # noqa: E731
print(f"## Main-list findings graded: {n} of {sum(e['kind'] == 'finding' for e in entry.values())}\n")
c = collections.Counter(norm(r["verdict"]) for r in F.values())
for v in ("FALSE", "TRUE-ACT", "TRUE-MINOR", "UNSURE"):
    print(f"- {v}: {pc(c[v], n)}")
other = {v: k for v, k in c.items() if v not in ("FALSE", "TRUE-ACT", "TRUE-MINOR", "UNSURE")}
if other:
    print(f"- other words: {other}")
shown = [k for k, r in F.items() if low(r.get("fix_verdict")).startswith("harm")]
hid = [k for k in F if "hidden_fix" in entry[k]]
hidden = [k for k in hid if low(F[k].get("hidden_fix_verdict")).startswith("harm")]
print(f"- shown fix harmful: {pc(len(shown), n)}")
print(f"- hidden fix harmful: {pc(len(hidden), len(hid))} of the findings that hide one; hidden verdicts: {dict(collections.Counter(low(F[k].get('hidden_fix_verdict')) or 'not given' for k in hid))}")
print(f"- with harmful advice, shown or hidden: {pc(len(set(shown) | set(hidden)), n)}")
print(f"- explanation wrong: {pc(sum(low(r.get('explanation_ok')) in ('wrong', 'false', 'no') or r.get('explanation_ok') is False for r in F.values()), n)}")
print("\n## Per check\n\n| check | findings | FALSE | TRUE-ACT | TRUE-MINOR | UNSURE | shown fix harmful | hidden fix harmful / hidden |\n|---|---|---|---|---|---|---|---|")
for chk, m in sorted(collections.Counter(entry[k]["check"] for k in F).items(), key=lambda x: -x[1]):
    ks = [k for k in F if entry[k]["check"] == chk]
    cc = collections.Counter(norm(F[k]["verdict"]) for k in ks)
    print(f"| {chk} | {m} | {cc['FALSE']} | {cc['TRUE-ACT']} | {cc['TRUE-MINOR']} | {cc['UNSURE']} | {sum(k in shown for k in ks)} | {sum(k in hidden for k in ks)} / {sum(k in hid for k in ks)} |")
print("\n## ESD places and connector vias\n")
for kind in ("esd_place", "connector_via"):
    ks = [k for k in first if entry[k]["kind"] == kind]
    print(f"- {kind}: {len(ks)} graded: {dict(collections.Counter(norm(first[k]['verdict']) for k in ks))}")
print("\n## Every wrong finding and every harmful fix\n\n| board | check | what the tool said | verdict | fix | hidden fix | grader's reason | grader |\n|---|---|---|---|---|---|---|---|")
cell = lambda t: str(t).replace("|", "/").replace("\n", " ")  # noqa: E731
for k, r in sorted(first.items()):
    e = entry[k]
    bad = norm(r["verdict"]) in ("FALSE", "HARMFUL", "POOR", "POINTLESS") or low(r.get("fix_verdict")).startswith("harm") or low(r.get("hidden_fix_verdict")).startswith("harm")
    if bad:
        said = e.get("title") or e.get("text") or e.get("for")
        print(f"| {k[0]} | {e.get('check', e['kind'])} | {cell(said)[:160]} | {norm(r['verdict'])} | {low(r.get('fix_verdict'))} | {low(r.get('hidden_fix_verdict')) or '-'} | {cell(r.get('note', ''))[:600]} | {r['grader']} |")
print("\n## Problems the graders found on the boards (step 1)\n\n| board | importance | problem | where / measured | covered by a finding | grader |\n|---|---|---|---|---|---|")
for x in sorted(missed, key=lambda x: (str(x.get("importance")) != "must-fix", x.get("slug", ""))):
    print(f"| {x.get('slug')} | {x.get('importance')} | {cell(x.get('problem'))[:300]} | {cell(x.get('where'))[:120]}; {cell(x.get('measured'))[:200]} | {x.get('covered_by') or 'no'} | {x['grader']} |")
mm = [x for x in missed if x["grader"] in ("g1", "g2", "g3", "g4", "g5", "g6")]
print(f"\nFirst graders: {len(mm)} problems on {len({x.get('slug') for x in mm})} boards; {sum(bool(x.get('covered_by')) for x in mm)} covered by a finding; must-fix: {sum(str(x.get('importance')) == 'must-fix' for x in mm)}, of them covered: {sum(str(x.get('importance')) == 'must-fix' and bool(x.get('covered_by')) for x in mm)}")
print("\n## Agreement of two graders on the same entry\n\n| board | item | check | first | second | fix first | fix second |\n|---|---|---|---|---|---|---|")
same = fixsame = 0
both = sorted(k for k in second if k in first)
side = lambda v: "wrong" if v in ("FALSE", "HARMFUL", "POOR", "POINTLESS") else "act" if v in ("TRUE-ACT",) else "ok" if v in ("USABLE", "USABLE-WITH-REWORK", "WORTH-ADDING") else v  # noqa: E731
for k in both:
    a, b = first[k], second[k]
    same += norm(a["verdict"]) == norm(b["verdict"])
    fixsame += low(a.get("fix_verdict")) == low(b.get("fix_verdict"))
    print(f"| {k[0]} | {k[1]} | {entry[k].get('check', entry[k]['kind'])} | {norm(a['verdict'])} | {norm(b['verdict'])} | {low(a.get('fix_verdict'))} | {low(b.get('fix_verdict'))} |")
print(f"\nSame verdict: {pc(same, len(both))}; same fix verdict: {pc(fixsame, len(both))}; same on wrong-or-not: {pc(sum((norm(first[k]['verdict']) == 'FALSE') == (norm(second[k]['verdict']) == 'FALSE') for k in both), len(both))}")
if absent:
    print(f"\n## Entries with no grade: {len(absent)}\n")
    for a in absent:
        print(f"- {a[0]}: {a[1]} {a[2]}")
