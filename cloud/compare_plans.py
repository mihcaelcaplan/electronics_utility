"""Is the planning of the fixes the same in two versions of the advisor, to the last digit?

  python proof.py run TREE OUT BOARD.kicad_pcb ...    TREE: the folder that holds emc_advisor/. One process per board; @FILE reads the list from a file.
  python proof.py compare OUT_BEFORE OUT_AFTER        says which boards differ and where first; exit code 1 if any does.

Kept per board, floats exact: every plan of every call of plan_fixes, in order (vias, tracks, cuts, trims, texts, numbers), every finding as it stands
after it, and the same twice more on the same board: as if KiCad had turned down every second via and cut, then as if it had turned down every
pour cut. That shows whether anything of one plan leaks into the next. No setup or picked part is used that does not lie beside the board."""
import hashlib, json, os, re, subprocess, sys, time, warnings
from pathlib import Path


def canon(x):
    if isinstance(x, dict): return {str(k): canon(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)): return [canon(v) for v in x]
    if isinstance(x, (set, frozenset)): return sorted(map(repr, x))
    if hasattr(x, "wkb_hex"): return x.wkb_hex
    if hasattr(x, "tolist"): return canon(x.tolist())
    if hasattr(x, "to_dict"): return canon(x.to_dict())
    return re.sub(r" at 0x[0-9a-f]+", "", repr(x))


def one(tree, out, board):
    warnings.filterwarnings("ignore")
    sys.path.insert(0, tree)
    import resource
    from emc_advisor import analysis, fixes
    calls, secs, last, plan = [], [], [], fixes.plan_fixes

    def asked(ctx, findings, *a, **k):
        t = time.process_time()
        r = plan(ctx, findings, *a, **k)
        secs.append(time.process_time() - t)
        calls.append({"plans": {i: canon({**vars(p), "all": p.to_dict()}) for i, p in r.items()}, "order": list(r), "findings": [canon(vars(f)) for f in findings]})
        last[:] = [ctx, findings, a, k, r]
        return r

    fixes.plan_fixes = analysis.plan_fixes = asked
    p, name = Path(board), Path(board).stem + "-" + hashlib.sha1(board.encode()).hexdigest()[:5]
    rec = {"board": name}
    try:
        analysis.analyse(p)
        first = sum(secs)
        if last:
            ctx, findings, a, k, r = last
            rej = a[0]
            no = {x for q in r.values() for i, x in enumerate(q.keys()) if i % 2 == 0}
            r2 = asked(ctx, findings, fixes.Rejected(set(rej) | no, rej.areas, rej.last), *a[1:], **k)
            asked(ctx, findings, fixes.Rejected({x for q in r2.values() for x in q.keys() if x.startswith("zone:")}), *a[1:], **k)
        rec |= {"calls": calls, "seconds": [round(first, 3), *(round(x, 3) for x in secs[-2:])], "peak_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1e6 if sys.platform == "darwin" else 1e3)}
    except Exception as e:
        rec["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    Path(out).mkdir(parents=True, exist_ok=True)
    (Path(out) / (name + ".json")).write_text(json.dumps(rec, sort_keys=True))
    print(name[:44], rec.get("error") or f"plans {[len(c['order']) for c in calls]} vias {sum(len(q['vias']) for c in calls for q in c['plans'].values())} cuts and trims {sum(len(q['variants']) for c in calls for q in c['plans'].values())} seconds {rec['seconds']}", flush=True)


def where(a, b, path=""):
    if type(a) is not type(b): return f"{path}: {str(a)[:80]} | {str(b)[:80]}"
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b: return f"{path}/{k}: only on one side"
            if a[k] != b[k]: return where(a[k], b[k], f"{path}/{k}")
    if isinstance(a, list):
        if len(a) != len(b): return f"{path}: {len(a)} | {len(b)} entries"
        for i, (x, y) in enumerate(zip(a, b)):
            if x != y: return where(x, y, f"{path}[{i}]")
    return f"{path}: {str(a)[:120]} | {str(b)[:120]}"


def compare(before, after):
    A, B = ({f.name: json.loads(f.read_text()) for f in Path(d).glob("*.json")} for d in (before, after))
    bad, sa, sb, plans = [], [0.0] * 3, [0.0] * 3, 0
    for n in sorted(set(A) | set(B)):
        a, b = A.get(n), B.get(n)
        if a is None or b is None:
            bad.append(f"{n}: only on one side")
            continue
        if (a.get("calls"), a.get("error")) != (b.get("calls"), b.get("error")):
            bad.append(f"{n}: {where({k: a.get(k) for k in ('calls', 'error')}, {k: b.get(k) for k in ('calls', 'error')})}")
        for s, r in ((sa, a), (sb, b)):
            for i, x in enumerate(r.get("seconds", [])[:3]): s[i] += x
        plans += sum(len(c["order"]) for c in a.get("calls", []))
    both = [n for n in A if n in B and "calls" in A[n] and "calls" in B[n]]
    for n in sorted(both, key=lambda n: -A[n]["seconds"][0])[:15]:
        print(f"{n[:44]:44} first plan {A[n]['seconds'][0]:6.2f} -> {B[n]['seconds'][0]:6.2f} s, peak {A[n]['peak_mb']:.0f} -> {B[n]['peak_mb']:.0f} MB")
    print(f"{len(both)} boards planned, {len(set(A) & set(B)) - len(both)} refused by both, {plans} plans compared. CPU s first / after refusals / without cuts: {[round(x, 1) for x in sa]} -> {[round(x, 1) for x in sb]}")
    if not both:
        print("NOTHING COMPARED")
        return True
    print("\n".join(["DIFFERENT:", *bad]) if bad else "NO DIFFERENCE")
    return bool(bad)


if __name__ == "__main__":
    if sys.argv[1] == "compare": sys.exit(compare(*sys.argv[2:4]))
    tree, out, *boards = sys.argv[2:]
    boards = [b for x in boards for b in (Path(x[1:]).read_text().split("\n") if x[0] == "@" else [x]) if b]
    if len(boards) > 1:
        for b in boards: subprocess.run([sys.executable, __file__, "run", tree, out, b])
    else: one(str(Path(tree).resolve()), out, boards[0])
