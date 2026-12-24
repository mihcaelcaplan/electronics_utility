"""Have the AI review look at graded boards, for the page's tab Tests. This one costs money: about what the last line says per board.

    python cloud/blind/review_graded.py --fetch-only [slug ...]     only fetch the boards, as replay.py does
    python cloud/blind/review_graded.py [--most-usd 25] [slug ...]  review them; by default the 20 of FIRST

Each review goes to review-results/<slug>.json. A board that has one already is left alone (--again: not). The reviewer sees neither the grades nor
the graders' notes. Judge its findings on the page, tab Tests; nothing is graded by this script."""
import argparse, csv, pathlib, sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent.parent)]
import replay  # noqa: E402

# most of the must-fix problems the rule checks missed, some boards they did well on, and two where graders found nothing that must change
FIRST = """sync-buck-58w llc-1200w-v4 hvgene am32-esc-natsumi smart-motor-driver raziz1-bt-speaker pd-power-bank-30w ac-dc-24v-5a steam-powerplant-dcdc3
spirit-cm5-carrier moco-rc1 sbc-allwinner-v3s qsic classe-d-v2 rioctrl-controller zynq-a9-mb artix-dev-board micromanipulator-control battiny-guard-pmg001 thunderscope-rev5-3""".split()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("slugs", nargs="*")
    ap.add_argument("--fetch-only", action="store_true")
    ap.add_argument("--again", action="store_true")
    ap.add_argument("--effort", default="medium", choices=["low", "medium", "high", "xhigh"])
    ap.add_argument("--most-usd", type=float, default=25.0, help="for all of them together")
    a = ap.parse_args()
    boards = {r["slug"]: r["url"] for r in csv.DictReader(open(HERE / "boards.tsv"), delimiter="\t")}
    slugs, sha = a.slugs or (list(boards) if a.fetch_only else FIRST), replay.recorded()
    if unknown := [s for s in slugs if s not in boards]:
        ap.error(f"not in boards.tsv: {', '.join(unknown)}")
    from emc_advisor import graded

    paths = {}
    for s in slugs:
        paths[s], why = replay.fetch(s, boards[s], sha.get(s), graded.cache())
        print(f"{s}: {why or 'there'}")
    if a.fetch_only:
        return 0
    from emc_advisor.analysis import analyse
    from emc_advisor.review_routes import kept, make, store
    from emc_advisor.reviewer import MAX_USD, ReviewFailed, Run
    from emc_advisor.signin import SignIn, in_words

    client, spent, done = SignIn().client(), 0.0, 0
    for s in slugs:
        if not paths[s] or not a.again and "review" in kept(store(pathlib.Path(paths[s]))):
            continue
        if spent >= a.most_usd:
            print(f"stopped: ${spent:.2f} of ${a.most_usd:.2f} used")
            break
        run = Run()
        try:
            r = make(pathlib.Path(paths[s]), analyse(paths[s])[1], client, run, effort=a.effort, most_usd=min(MAX_USD, a.most_usd - spent), go_on=False)
            print(f"{s}: {len(r['findings'])} findings, {r['questions']} questions, {r['turns']} turns, ${r['usd']:.2f}, {r['seconds']} s")
            done += 1
        except ReviewFailed as e:
            print(f"{s}: {e}")
        except Exception as e:
            print(f"{s}: {in_words(e)}")
            if type(e).__name__ in ("AuthenticationError", "PermissionDeniedError", "TypeError"):
                return 1
        spent += run.usd or 0
    print(f"{done} reviews, ${spent:.2f}" + (f", ${spent / done:.2f} each" if done else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
