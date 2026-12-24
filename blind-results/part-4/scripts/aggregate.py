"""aggregate.py: the graders' verdicts joined with the packs: counts, the table of wrong and harmful ones, agreement of the second grader."""
import collections, json, pathlib
W = pathlib.Path("/tmp/blind4")
pack = {e["item"]: dict(e, slug=b["slug"]) for g in range(1, 7) for b in json.load(open(W / f"grading/g{g}/pack.json")) for e in b["entries"]}
first = {r["item"]: dict(r, grader=f"g{g}") for g in range(1, 7) for r in json.load(open(W / f"grading/g{g}/out/g{g}.json"))}
second = {r["item"]: r for r in json.load(open(W / "grading/g7/out/g7.json"))}
assert set(first) == set(pack), (set(pack) - set(first), set(first) - set(pack))
F = [i for i in pack if pack[i]["kind"] == "finding"]
out = []
def share(n, d): return f"{n} of {d} ({100 * n / d:.0f} %)" if d else "0"
v = collections.Counter(first[i]["verdict"] for i in F)
out.append(f"main-list findings graded: {len(F)}; " + ", ".join(f"{k} {share(n, len(F))}" for k, n in v.most_common()))
shown_h = [i for i in F if first[i].get("fix_verdict") == "harmful"]
hid = [i for i in F if "fix_HIDDEN_until_user_confirms" in pack[i]]
hid_h = [i for i in hid if first[i].get("hidden_fix_verdict") == "harmful"]
out.append(f"harmful fix shown: {share(len(shown_h), len(F))}; hidden fixes: {len(hid)}, judged {dict(collections.Counter(str(first[i].get('hidden_fix_verdict')) for i in hid))}, harmful {len(hid_h)}")
out.append(f"explanation wrong: {share(sum(first[i].get('explanation_ok') == 'wrong' for i in F), len(F))}; fix verdicts {dict(collections.Counter(str(first[i].get('fix_verdict')) for i in F))}")
out.append("\nper check: check | n | TRUE-ACT | TRUE-MINOR | FALSE | UNSURE | harmful fix shown | harmful hidden")
by = collections.defaultdict(list)
for i in F: by[pack[i]["check"]].append(i)
for c, its in sorted(by.items(), key=lambda x: -len(x[1])):
    cv = collections.Counter(first[i]["verdict"] for i in its)
    out.append(f"{c} | {len(its)} | {cv['TRUE-ACT']} | {cv['TRUE-MINOR']} | {cv['FALSE']} | {cv['UNSURE']} | {sum(i in shown_h for i in its)} | {sum(i in hid_h for i in its)}")
for kind in ("esd_place", "connector_via"):
    its = [i for i in pack if pack[i]["kind"] == kind]
    out.append(f"{kind}: {len(its)}: {dict(collections.Counter(first[i]['verdict'] for i in its))}")
out.append("\nper board: " + "; ".join(f"{s} {dict(collections.Counter(first[i]['verdict'] for i in F if pack[i]['slug'] == s))}" for s in sorted({pack[i]['slug'] for i in F})))
both = [i for i in second if i in first]
same = [i for i in both if first[i]["verdict"] == second[i]["verdict"]]
fb = [i for i in both if pack[i]["kind"] == "finding"]
out.append(f"\nsecond grader: {len(both)} entries on {len({pack[i]['slug'] for i in both})} boards; same verdict {share(len(same), len(both))}; findings only {share(sum(first[i]['verdict'] == second[i]['verdict'] for i in fb), len(fb))}; "
           f"FALSE or not agreed {share(sum((first[i]['verdict'] == 'FALSE') == (second[i]['verdict'] == 'FALSE') for i in fb), len(fb))}; fix verdict same {share(sum(str(first[i].get('fix_verdict')) == str(second[i].get('fix_verdict')) for i in fb), len(fb))}")
out.append("disagreements:")
for i in both:
    if first[i]["verdict"] != second[i]["verdict"]:
        out.append(f"  {i} [{pack[i].get('check', pack[i]['kind'])}] {first[i]['grader']}: {first[i]['verdict']} / g7: {second[i]['verdict']} | {pack[i].get('title', pack[i].get('for', ''))[:80]}")
out.append("\nWRONG OR HARMFUL (first graders; second grader's verdict where there is one):")
for i in pack:
    r = first[i]
    bad = r["verdict"] in ("FALSE", "HARMFUL", "POOR") or r.get("fix_verdict") == "harmful" or r.get("hidden_fix_verdict") == "harmful"
    s = second.get(i)
    if bad or s and (s["verdict"] in ("FALSE", "HARMFUL", "POOR") or s.get("fix_verdict") == "harmful" or s.get("hidden_fix_verdict") == "harmful"):
        p = pack[i]
        out.append(f"\n## {i} [{p.get('check', p['kind'])}] {r['grader']}: {r['verdict']}, fix {r.get('fix_verdict')}, hidden {r.get('hidden_fix_verdict')}, expl {r.get('explanation_ok')}" + (f" || g7: {s['verdict']}, fix {s.get('fix_verdict')}, hidden {s.get('hidden_fix_verdict')}" if s else ""))
        out.append(f"TOOL: {p.get('title', p.get('text', p.get('for', '')))} | FIX: {p.get('fix_shown_to_user', p.get('plan', ''))[:260]}" + (f" | HIDDEN: {p['fix_HIDDEN_until_user_confirms'][:260]}" if "fix_HIDDEN_until_user_confirms" in p else ""))
        out.append(f"GRADER: {r['note'][:700]}" + (f"\nG7: {s['note'][:400]}" if s else ""))
out.append("\nMISSED (must-fix):")
for g in range(1, 8):
    for m in json.load(open(W / f"grading/g{g}/out/g{g}_missed.json")):
        if "must" in str(m.get("importance", "")).lower():
            out.append(f"  g{g} {m['slug']}: {str(m['problem'])[:260]} | where {str(m.get('where'))[:80]} | measured {str(m.get('measured'))[:140]} | covered_by {m.get('covered_by')}")
n = collections.Counter((g, str(m.get("importance")), m.get("covered_by") is None) for g in range(1, 7) for m in json.load(open(W / f"grading/g{g}/out/g{g}_missed.json")))
tot = collections.Counter((k[1], k[2]) for k in n.elements())
out.append(f"\nstep-1 problems (first graders): {dict((f'{a}, {'not covered' if b else 'covered'}', c) for (a, b), c in tot.items())}")
(W / "aggregate.txt").write_text("\n".join(out))
print("\n".join(out))
