"""Is the tool useful on boards nobody chose for it? Public boards picked at random, reviewed once and graded blind.

    python cloud/blind/fresh.py run NAME BOARDS.json [--group a] [--jobs 5] [--tree FOLDER] [slug ...]
    python cloud/blind/fresh.py show NAME [NAME ...]

BOARDS.json: [{"slug", "path", "group", ...}], board files outside the repository. For each board, on the Claude subscription (by_code.py):

1. the rule checks' main list and one AI review;
2. two graders, Opus and Sonnet, who get both lists shuffled into one and are not told where an entry is from (grade.py). Each names the
   board's worst problems before it sees the list;
3. a match of those worst problems with the two lists.

``show``: what share of the entries both graders would act on, how many are called wrong, and how many of the must-fix problems the graders named
themselves the tool had found. The graders use the tool's own measurements, and one of them is the model that reviews: this says whether the
advice is sound, not whether the geometry is right, which the tests and KiCad's own check are for. The results stay in review-results/fresh/."""
import argparse, concurrent.futures, json, multiprocessing, pathlib, random, sys, time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import by_code  # noqa: E402
import grade  # noqa: E402
import tune  # noqa: E402

KEPT = tune.ROOT / "review-results/fresh"
GRADERS = {"opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6"}


def one(slug: str, path: str, file: str) -> dict:
    from emc_advisor.analysis import analyse

    f, t0 = pathlib.Path(file), time.time()
    row = json.loads(f.read_text()) if f.exists() else {"slug": slug}
    try:
        if "rules" not in row:
            res = analyse(path)[1]
            row["rules"] = [{k: x[k] for k in ("id", "check", "title", "explanation", "fix", "refs", "nets")} for x in res["findings"] if x["list"] == "main" and not x["merged_into"]]
            row["warnings"] = [w["code"] for w in res["warnings"] if w["severity"] != "info"]
        if (row.get("ai") or {}).get("status") not in ("ok", "failed"):
            row["ai"] = tune.review_one(path, "code", "claude-opus-5-6", "medium", 1.5)
            if row["ai"]["status"] == "error":
                return {"slug": slug, "error": row["ai"]["error"], "stop": row["ai"].get("stop")}
            tune._write(f, row)
        if "pack" not in row:
            found = (row["ai"].get("review") or {}).get("findings", [])
            out = [{"kind": "ai", "id_there": x["id"], "importance": x["importance"], "text": {k: x[k] for k in ("title", "problem", "action")}} for x in found]
            out += [{"kind": "rule", "id_there": x["id"], "check": x["check"], "text": {"title": x["title"], "problem": x["explanation"], "action": x["fix"]}} for x in row["rules"]]
            random.Random(slug).shuffle(out)
            row["pack"] = [{**x, "id": f"g{i}"} for i, x in enumerate(out, 1)]
            tune._write(f, row)
        row.setdefault("grades", {})
        left = [n for n in GRADERS if n not in row["grades"]]
        with concurrent.futures.ThreadPoolExecutor(2) as both:
            for n, got in [(n, both.submit(grade.judge, path, row["pack"], GRADERS[n], "medium")) for n in left]:
                row["grades"][n] = got.result()
                tune._write(f, row)
        row.setdefault("matched", {})
        for n in GRADERS:
            if n not in row["matched"]:
                own = [{"n": i, **p} for i, p in enumerate(row["grades"][n]["worst"])]
                lists = [{"id": x["id"], "title": x["text"]["title"], "problem": x["text"]["problem"], "why": "", "action": x["text"]["action"], "refs": [], "nets": []} for x in row["pack"]]
                row["matched"][n] = tune.match(own, [], lists, "code")[0]["problems"]
                tune._write(f, row)
        return {**row, "seconds": round(time.time() - t0)}
    except Exception as e:
        return {"slug": slug, "error": f"{type(e).__name__}: {str(e)[:300]}", "stop": isinstance(e, by_code.NotSignedIn)}


def run(a) -> int:
    by_code.signed_in()
    folder, tree = KEPT / a.name, str(pathlib.Path(a.tree).resolve())
    setting = {"code": tune.code_key(tree)}
    if (folder / "setting.json").exists() and json.loads((folder / "setting.json").read_text()) != setting:
        print(f"{a.name} was run with other code: take another name")
        return 1
    tune._write(folder / "setting.json", setting)
    boards = [b for b in json.loads(pathlib.Path(a.boards).read_text()) if (b["slug"] in a.slugs if a.slugs else b["group"] == a.group)]
    stop = ""
    with concurrent.futures.ProcessPoolExecutor(a.jobs, multiprocessing.get_context("spawn"), initializer=tune.use, initargs=(tree,)) as pool:
        for d in concurrent.futures.as_completed([pool.submit(one, b["slug"], b["path"], str(folder / f"{b['slug']}.board.json")) for b in boards]):
            if d.cancelled():
                continue
            r = d.result()
            print(f"{r['slug']}: " + (r.get("error") or f"{sum(x['kind'] == 'ai' for x in r['pack'])} from the review, {len(r['rules'])} from the rules, {r['seconds']} s"), flush=True)
            if r.get("stop") and not stop:
                stop = r["error"]
                pool.shutdown(wait=False, cancel_futures=True)
    print(f"stopped: {stop}; the same command goes on later" if stop else "done")
    show([a.name])
    return bool(stop)


def read(name: str) -> list[dict]:
    return [r for f in sorted((KEPT / name).glob("*.board.json")) if len((r := json.loads(f.read_text())).get("matched", {})) == len(GRADERS)]


def verdicts(row: dict, x: dict) -> list[str]:
    return [row["grades"][n]["grades"][x["id"]]["verdict"] for n in GRADERS]


def show(names: list[str]) -> None:
    for name in names:
        rows = read(name)
        print(f"\n{name}: {len(rows)} boards")
        if not rows:
            continue
        print(f"  {'':22}entries  a board  both act  one acts  neither  wrong by one  by both  harmful")
        for what, own in (("review", lambda x: x["kind"] == "ai"), ("  called must-fix", lambda x: x.get("importance") == "must_fix"), ("  worth fixing", lambda x: x.get("importance") == "worth_fixing"), ("rules", lambda x: x["kind"] == "rule")):
            of = [(r, x) for r in rows for x in r["pack"] if own(x)]
            v = [verdicts(r, x) for r, x in of]
            harm = sum(any(r["grades"][n]["grades"][x["id"]]["remedy"] == "harmful" for n in GRADERS) for r, x in of)
            if of:
                n, act = len(of), [w.count("TRUE-ACT") for w in v]
                print(f"  {what:22}{n:7}{n / len(rows):9.1f}{act.count(2) / n:10.0%}{act.count(1) / n:10.0%}{act.count(0) / n:9.0%}{sum(w.count('FALSE') == 1 for w in v):14}{sum(w.count('FALSE') == 2 for w in v):9}{harm:9}")
        for kind in ("must-fix", "worth-fixing"):
            for who, own in (("review or rules", ("ai", "rule")), ("review", ("ai",)), ("rules", ("rule",))):
                got = []
                for r in rows:
                    of = {x["id"]: x["kind"] for x in r["pack"]}
                    for n in GRADERS:
                        for i, p in enumerate(r["grades"][n]["worst"]):
                            m = r["matched"][n][str(i)]
                            if p["importance"] == kind:
                                got.append(tune.CREDIT[m["match"]] if any(of[b] in own for b in m["by"]) else 0.0)
                if got:
                    print(f"  of {len(got)} {kind} problems the graders named first: {sum(got) / len(got):.0%} found by {who}")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="do", required=True)
    r = sub.add_parser("run")
    r.add_argument("name")
    r.add_argument("boards")
    r.add_argument("slugs", nargs="*")
    r.add_argument("--group", default="a")
    r.add_argument("--jobs", type=int, default=5)
    r.add_argument("--tree", default=str(tune.ROOT))
    sub.add_parser("show").add_argument("names", nargs="+")
    a = p.parse_args()
    return run(a) if a.do == "run" else show(a.names) or 0


if __name__ == "__main__":
    sys.exit(main())
