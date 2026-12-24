"""tally.py RES GRADING: counts from the graders' JSON files. First graders are grader1..6; grader7 graded six boards a second time."""
import json, sys, collections
from pathlib import Path

res, grading = Path(sys.argv[1]), Path(sys.argv[2])
packs = {p.stem: json.loads(p.read_text()) for p in sorted((res / "packs").glob("grader*.json"))}
entry = {it["item"]: it for p in packs.values() for b in p["boards"] for it in b["entries"]}
grades = {}
for g in packs:
    f = grading / g / "out" / f"{g}.json"
    grades[g] = {r["item"]: r for r in json.loads(f.read_text())} if f.exists() else {}
norm = lambda v: (v or "").strip().upper().replace("_", "-")
first = {i: r for g in list(packs)[:6] for i, r in grades[g].items()}
out = []
say = out.append
missing = [i for g in list(packs)[:6] for b in packs[g]["boards"] for it in b["entries"] if (i := it["item"]) not in first]
say(f"entries in packs: {len(entry)}; graded by a first grader: {len(first)}; not graded: {missing}")
finds = {i: r for i, r in first.items() if entry.get(i, {}).get("kind") == "finding"}
n = len(finds)


def share(c, k):
    return f"{c[k]} of {n} ({100 * c[k] / n:.0f}%)" if n else "0"


v = collections.Counter(norm(r.get("verdict")) for r in finds.values())
say("findings: " + ", ".join(f"{k} {share(v, k)}" for k in ("TRUE-ACT", "TRUE-MINOR", "FALSE", "UNSURE")) + (f"; other: { {k: c for k, c in v.items() if k not in ('TRUE-ACT', 'TRUE-MINOR', 'FALSE', 'UNSURE')} }" if set(v) - {"TRUE-ACT", "TRUE-MINOR", "FALSE", "UNSURE"} else ""))
harm_shown = [i for i, r in finds.items() if "harm" in (r.get("fix_verdict") or "").lower()]
harm_hidden = [i for i, r in finds.items() if "harm" in str(r.get("hidden_fix_verdict") or "").lower()]
hidden = [i for i in finds if entry[i].get("fix_HIDDEN_from_user_until_confirmed")]
say(f"harmful fix shown: {len(harm_shown)} of {n}: {harm_shown}")
say(f"harmful fix hidden: {len(harm_hidden)} of {len(hidden)} findings with a hidden fix: {harm_hidden}; hidden verdicts: {dict(collections.Counter(str(finds[i].get('hidden_fix_verdict')) for i in hidden))}")
say(f"fix verdicts: {dict(collections.Counter((r.get('fix_verdict') or '').lower() for r in finds.values()))}; explanation: {dict(collections.Counter(str(r.get('explanation_ok')).lower() for r in finds.values()))}")
say("\nper check: check | n | act | minor | false | unsure | harmful shown | harmful hidden")
per = collections.defaultdict(collections.Counter)
for i, r in finds.items():
    c = entry[i]["check"]
    per[c][norm(r.get("verdict"))] += 1; per[c]["n"] += 1
    per[c]["hs"] += i in harm_shown; per[c]["hh"] += i in harm_hidden
for c, k in sorted(per.items(), key=lambda kv: -kv[1]["n"]):
    say(f"  {c} | {k['n']} | {k['TRUE-ACT']} | {k['TRUE-MINOR']} | {k['FALSE']} | {k['UNSURE']} | {k['hs']} | {k['hh']}")
esd = {i: r for i, r in first.items() if entry.get(i, {}).get("kind") == "esd_place"}
say(f"\nesd places: {dict(collections.Counter(norm(r.get('verdict')) for r in esd.values()))}")
say("\nwrong findings and harmful fixes:")
for i, r in sorted(finds.items()):
    if norm(r.get("verdict")) == "FALSE" or i in harm_shown or i in harm_hidden:
        say(f"  {i} [{entry[i]['check']}] {norm(r.get('verdict'))} fix:{r.get('fix_verdict')} hidden:{r.get('hidden_fix_verdict')} | {entry[i]['title'][:110]} | {str(r.get('note'))[:600]}")
for i, r in sorted(esd.items()):
    if norm(r.get("verdict")) in ("HARMFUL", "POOR"):
        say(f"  {i} [esd_place] {norm(r.get('verdict'))} | {str(r.get('note'))[:400]}")
# agreement of the second grader
second = grades.get("grader7", {})
both = [i for i in second if i in first]
same = [i for i in both if norm(second[i].get("verdict")) == norm(first[i].get("verdict"))]
fb = [i for i in both if entry[i]["kind"] == "finding"]
say(f"\nsecond grader: {len(both)} entries graded twice; same verdict on {len(same)} ({100 * len(same) / max(1, len(both)):.0f}%)")
say(f"  findings only: {sum(norm(second[i].get('verdict')) == norm(first[i].get('verdict')) for i in fb)} of {len(fb)}; act-or-not agrees on {sum((norm(second[i].get('verdict')) == 'TRUE-ACT') == (norm(first[i].get('verdict')) == 'TRUE-ACT') for i in fb)}; wrong-or-not agrees on {sum((norm(second[i].get('verdict')) == 'FALSE') == (norm(first[i].get('verdict')) == 'FALSE') for i in fb)}")
for i in both:
    if i not in same:
        say(f"  differ {i} [{entry[i].get('check', entry[i]['kind'])}] first {norm(first[i].get('verdict'))} / second {norm(second[i].get('verdict'))}: {entry[i].get('title', '')[:90]}")
miss = []
for g in packs:
    f = grading / g / "out" / f"{g}_missed.json"
    if f.exists():
        miss += [dict(m, grader=g) for m in json.loads(f.read_text())]
unc = [m for m in miss if not m.get("covered_by") and m["grader"] != "grader7"]
say(f"\nstep 1 problems (first graders): {sum(m['grader'] != 'grader7' for m in miss)}; not covered by any finding: {len(unc)}; of those must-fix: {sum('must' in str(m.get('importance')).lower() for m in unc)}")
for m in unc:
    say(f"  {m.get('slug')} [{m.get('importance')}] {str(m.get('problem'))[:230]} | {str(m.get('measured'))[:160]}")
print("\n".join(out))
(res / "tally.txt").write_text("\n".join(out) + "\n")
