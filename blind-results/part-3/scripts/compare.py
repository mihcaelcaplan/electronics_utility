"""This round against the final test (56 boards, 153 findings): exact Fisher p, Wilson 95 % ranges, and a bootstrap over boards."""
import json, sys, random
from math import comb, sqrt
from pathlib import Path
G = Path(sys.argv[1])
rows = [r for k in range(1, 7) for r in json.loads((G/f"grader{k}/out/grader{k}.json").read_text()) if r["kind"] == "finding"]
def fisher(a, n, c, m):
    N, K = n + m, a + c; p = lambda x: comb(K, x) * comb(N - K, n - x) / comb(N, n); p0 = p(a)
    return sum(p(x) for x in range(max(0, n - N + K), min(n, K) + 1) if p(x) <= p0 * (1 + 1e-9))
def wilson(a, n, z=1.96):
    q = a / n; d = 1 + z*z/n; c = (q + z*z/2/n) / d; h = z * sqrt(q*(1-q)/n + z*z/4/n/n) / d; return 100*(c-h), 100*(c+h)
by = {}
for r in rows: by.setdefault(r["slug"], []).append(r)
random.seed(1); S = list(by)
for name, t, old in (("wrong", lambda r: r["verdict"] == "FALSE", 29), ("act", lambda r: r["verdict"] == "TRUE-ACT", 49), ("harmful", lambda r: "harmful" in (r["fix_verdict"], r["hidden_fix_verdict"]), 12)):
    a, n = sum(map(t, rows)), len(rows); sh = []
    for _ in range(10000):
        x = [r for s in random.choices(S, k=len(S)) for r in by[s]]; sh.append(100 * sum(map(t, x)) / len(x))
    sh.sort(); print(f"{name}: {a}/{n} = {100*a/n:.1f} %, Wilson {wilson(a,n)[0]:.0f}-{wilson(a,n)[1]:.0f}, by board {sh[250]:.0f}-{sh[9750]:.0f}; final test {old}/153 = {100*old/153:.1f} %; Fisher p = {fisher(a,n,old,153):.3f}")
print("boards with findings", len(by), "boards with a wrong one", sorted((s, sum(r["verdict"]=="FALSE" for r in v), len(v)) for s, v in by.items() if any(r["verdict"]=="FALSE" for r in v)))
print("explanation wrong among not-false", sum(r["explanation_ok"]=="wrong" and r["verdict"]!="FALSE" for r in rows), "helps by verdict", {v: (sum(r["verdict"]==v and r["fix_verdict"]=="helps" for r in rows), sum(r["verdict"]==v for r in rows)) for v in ("TRUE-ACT","TRUE-MINOR","FALSE")})
for r in rows:
    if r["verdict"] == "TRUE-ACT": print("ACT", r["item"], r["fix_verdict"], "|", r["note"][:170])
