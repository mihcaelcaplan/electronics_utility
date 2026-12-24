"""``emc_advisor review BOARD``: the AI review in a terminal."""

from __future__ import annotations

import sys

from .analysis import analyse, resolve_board_path


def show(r: dict) -> None:
    print(f"\n{r['summary']}")
    if r["not_ready"]:
        print(f"\nNOT READY FOR A REVIEW: {r['not_ready']}")
    for i, f in enumerate(r["findings"], 1):
        print(f"\n{i}. [{f['importance'].replace('_', ' ')}, {f['kind']}, {f['confidence']}] {f['title']}\n   {f['problem']}\n   Why: {f['why']}\n   Do: {f['action']}")
        if f["check"]:
            print(f"   Look up: {f['check']}")
        if f["unproven"]:
            print(f"   NOT MEASURED: {', '.join(f['unproven'])}")
        print("   Rests on: " + "; ".join(f"{e['id']} {e['asked']}" for e in f["evidence"]))
    for x in r["set_aside"]:
        print(f"\n- set aside: {x['title']}: {x['reason']}")
    if look := sum(v["verdict"] == "look" for v in r["verdicts"].values()):
        print(f"\nOf the rule checks' other findings, {look} deserve a look too: open the board in the advisor to see which.")
    if r.get("unfinished"):
        print(f"\nThe rule checks' other findings and the drawings are not complete. {r['unfinished']}")
    print(f"\nNot checked: {r['not_checked']}")
    cost = "cost not known" if r["usd"] is None else f"${r['usd']:.2f}"
    print(f"{r['turns']} turns, {r['questions']} questions ({r['unanswered']} without an answer), {r['seconds']} s, {cost}, tokens {r['tokens']}")


def main(args) -> int:
    path = resolve_board_path(args.board)
    result = analyse(path)[1]
    if args.brief or args.ask:
        from .brief import brief, explorer

        ex = explorer(path, result)
        print(brief(ex))
        if args.ask:
            print("\n" + ex.measure(args.ask))
        return 0
    try:
        from .review_routes import make
        from .reviewer import EFFORT, MAX_USD, Run, ReviewFailed
        from .signin import SignIn, in_words

        client = SignIn().client()
    except ImportError as e:
        print(f"{e}. The AI review needs the optional extra: pip install -e '.[ai]'", file=sys.stderr)
        return 1
    run = Run()
    run.on_step = lambda: print(f"  {run.steps[-1]['kind']}: {run.steps[-1]['text']}", file=sys.stderr)
    try:
        show(make(path, result, client, run, effort=args.effort or EFFORT, most_usd=args.most_usd or MAX_USD))
        return 0
    except ReviewFailed as e:
        print(e, file=sys.stderr)
    except Exception as e:
        print(in_words(e), file=sys.stderr)
    return 1
