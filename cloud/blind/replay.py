"""The graded entries of the blind rounds as a regular test: what became of each of them with the code at hand. No agents, a few minutes.

    python cloud/blind/replay.py [--tool TREE] [--cache FOLDER] [-j N] [--rows] [--json OUT] [slug ...]

Fetches the boards of boards.tsv into FOLDER (outside the repository; by default <temp folder>/emc-blind-boards), each checked against the
sha256 a part recorded, runs the tool of TREE (by default this checkout) on all of them, and looks up every row of blind-results/cases.json
in today's result. Board files are data: nothing in them is run, and none may be committed. The results are kept in FOLDER too, so the same
code is run only once: a comparison before and after a change costs one run.

How a row is found. blind-results/ids.json holds the tool's own identity of each graded finding, recorded once with the code that was graded
(--record; it demands the very title and names the grader saw). Today's finding of that identity is the row's. If there is none, a finding
of the same check with the same nets and the same parts is, if there is exactly one; if there are several, the row is "not matched" and
nothing is guessed. If there is none either, it is gone. A via at a connector is looked up in the finding it belongs to, by its place; a
place for a protection part by its connector and lines.

What became of it:
    same       in the main list, word for word what the grader saw; for a via or a place: still offered there
    changed    in the main list, with another title, explanation or fix; for a via: offered up to 3 mm from there
    question   in the main list, and it now asks first, which it did not
    member     shown under another entry of the main list
    note       among the notes
    gone       nothing is said any more; for a via or a place: none is offered
A row is wrong or harmful by its grade, not by this script; a true finding with a harmful fix counts there and under "worth acting on"."""
import argparse, collections, concurrent.futures, csv, hashlib, inspect, json, multiprocessing, os, pathlib, re, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
RESULTS = ROOT / "blind-results"
IDS = RESULTS / "ids.json"
STATES = ("same", "changed", "question", "member", "note", "gone", "not matched", "not read")
LISTED = ("same", "changed", "question", "member")
NEAR = 3.0  # mm: a via this close to the graded one is taken for the same one, moved
WRONG, ACT = ("FALSE", "POINTLESS", "POOR"), ("TRUE-ACT", "WORTH-ADDING", "USABLE", "USABLE-WITH-REWORK")


# ---- boards ------------------------------------------------------------------


def recorded() -> dict:
    """slug -> sha256 of the board file the graders had."""
    out = {}
    for f in sorted(RESULTS.glob("part-*/download.tsv")):
        for r in csv.DictReader(open(f), delimiter="\t"):
            if r["sha256"]:
                out[r["slug"]] = r["sha256"]
    return out


def get(url: str) -> bytes | None:
    for n in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "board-check"}), timeout=90) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 404, 410):
                return None
            err = e
        except OSError as e:
            err = e
        time.sleep(2 ** n)
    raise RuntimeError(f"{err}")


def fetch(slug: str, url: str, sha: str | None, cache: pathlib.Path) -> tuple[str, str]:
    """(path of the board, "") or ("", why not). A board counts as there once its folder has a file "complete"."""
    url = url.split("?")[0]
    pcb = cache / slug / urllib.parse.unquote(url.rsplit("/", 1)[1])
    if not sha:
        return "", "no part has a record of this file"
    try:
        if not (pcb.parent / "complete").exists():
            pcb.parent.mkdir(parents=True, exist_ok=True)
            for ext in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
                if (data := get(url[: -len(".kicad_pcb")] + ext)) is not None:
                    pcb.with_suffix(ext).write_bytes(data)
                elif ext == ".kicad_pcb":
                    return "", "could not be fetched"
            (pcb.parent / "complete").touch()
        if hashlib.sha256(pcb.read_bytes()).hexdigest() != sha:
            return "", "the file is not the one that was graded (sha256)"
    except (OSError, RuntimeError) as e:
        return "", str(e)[:200]
    return str(pcb), ""


# ---- today's result ----------------------------------------------------------


def use(tree: str) -> None:
    sys.path.insert(0, tree)


def code_key(tree: str) -> str:
    """Of the tool's own files and what ``run`` keeps: a result stands for as long as neither changes."""
    h = hashlib.sha256(inspect.getsource(run).encode())
    for f in sorted(p for p in (pathlib.Path(tree) / "emc_advisor").rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        h.update(f.name.encode() + b"\0" + hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()[:16]


def run(slug: str, path: str, kept: str) -> dict:
    """What the lookup needs of the tool's result on one board. ``kept``: file for it; a result with a crash in it is not kept."""
    if os.path.exists(kept):
        return json.load(open(kept))
    from emc_advisor import analysis

    t = time.time()
    try:
        res = analysis.analyse(path)[1]
    except Exception as e:
        return {"slug": slug, "error": f"{type(e).__name__}: {e}"[:300], "s": round(time.time() - t, 1)}
    rows = []
    for f in res["findings"]:
        e, p = f.get("esd_place"), f.get("preview") or {}
        rows.append({**{k: f[k] for k in ("id", "check", "title", "explanation", "fix", "nets", "refs", "list", "list_reason", "merged_into")}, "asks": bool(f["extra"].get("fix_waits_for")),
                     "esd": e and {k: e.get(k) for k in ("connector", "lines", "status", "text", "square")}, "vias": [v["at"] for v in p.get("vias", ())] if p.get("kind") == "io_ground" else []})
    out = {"slug": slug, "findings": rows, "errors": [f"{e['check']}: {e['error']}" for e in res["errors"]], "warnings": [w["message"] for w in res["warnings"]], "s": round(time.time() - t, 1)}
    if not out["errors"]:
        part = pathlib.Path(f"{kept}.{os.getpid()}")
        part.write_text(json.dumps(out))
        part.replace(kept)
    return out


# ---- a row and its finding ---------------------------------------------------


def graded() -> list[dict]:
    """Rows of cases.json, each with ``saw``: what the grader's pack said, in one shape for all parts."""
    sys.path.insert(0, str(HERE))
    from cases import packs

    pk, rows = {p: packs(p) for p in (1, 2, 3, 4)}, json.load(open(RESULTS / "cases.json"))
    for r in rows:
        e = pk[r["part"]][r["slug"], r["item"]]
        via = e.get("via") or {}
        r["saw"] = {"title": e.get("title") or e.get("for"), "nets": e.get("nets") or [], "refs": e.get("refs") or e.get("parts") or [], "explanation": e.get("explanation") or e.get("text"),
                    "fix": e.get("fix_shown_to_user") or e.get("fix"), "at": e.get("at") or e.get("via_at_mm") or via.get("at"), "connector": e.get("connector"), "lines": e.get("lines"),
                    "square": e.get("square") or e.get("square_mm")}
    return rows


def names(saw: dict, f: dict) -> bool:
    """The same nets and parts. A pack may hold only the first ones of a long list."""
    return all(sorted(saw[k]) == sorted(f[k][: len(saw[k])]) and (len(saw[k]) == len(f[k]) or len(saw[k]) >= 8) for k in ("nets", "refs"))


def find(r: dict, fs: list[dict], ids: dict) -> dict | None | str:
    """Today's finding of a graded one, None if it is gone, or why that cannot be told."""
    check, saw = r["check"] if r["kind"] == "finding" else "io_ground", r["saw"]
    known = ids.get(r["slug"], {}).get(r["item"])
    if known and (hit := [f for f in fs if f["id"] == known["id"]]):
        return hit[0]
    if known:
        saw = {**saw, "nets": known["nets"], "refs": known["refs"]}
    elif r["kind"] != "finding":
        return "its finding was never recorded"
    hit = [f for f in fs if f["check"] == check and names(saw, f) and f["id"] not in {k["id"] for k in ids.get(r["slug"], {}).values()}]
    if len(hit) > 1:
        return f"{len(hit)} findings name the same nets and parts"
    return hit[0] if hit else None if known else "its finding was never recorded"


def became(r: dict, today: dict, ids: dict) -> tuple[str, str]:
    """(state, what is said today or why it is not known)."""
    if "error" in today:
        return "not read", today["error"]
    fs, saw = today["findings"], r["saw"]
    if r["kind"] == "esd_place":
        hit = [f["esd"] for f in fs if f["esd"] and f["esd"]["connector"] == saw["connector"] and sorted(f["esd"]["lines"] or []) == sorted(saw["lines"])]
        if len(hit) > 1:
            return "not matched", f"{len(hit)} places for the same lines of {saw['connector']}"
        if not hit or saw["square"] and not hit[0]["square"]:
            return "gone", hit[0]["text"] if hit else ""
        same = hit[0]["text"] == saw["explanation"] and (hit[0]["square"] or {}).get("at") == (saw["square"] or {}).get("at")
        return "same" if same else "changed", hit[0]["text"]
    f = find(r, fs, ids)
    if isinstance(f, str):
        return "not matched", f
    if f is None:
        return "gone", ""
    if r["kind"] == "connector_via":
        d = min((((x - saw["at"][0]) ** 2 + (y - saw["at"][1]) ** 2) ** 0.5 for x, y in f["vias"]), default=99.0)
        return ("same" if d < 0.02 else "changed" if d <= NEAR else "gone"), f"{f['title']}; nearest via now {d:.2f} mm away" if d < 99 else f["title"] + "; no via"
    if f["list"] != "main":
        return "note", f["list_reason"]
    if f["merged_into"]:
        return "member", f["title"]
    if f["asks"] and not ids[r["slug"]][r["item"]]["asks"]:
        return "question", f["title"]
    return ("same" if all(saw[k] == f[k] for k in ("title", "explanation", "fix")) else "changed"), f"{f['title']} -> {f['fix']}"


def record(rows: list[dict], today: dict) -> int:
    """ids.json: the identity of every graded finding, from a run of the code that was graded. Each must show the title the grader saw."""
    out, bad = collections.defaultdict(dict), []
    for r in rows:
        if r["kind"] == "esd_place":
            continue
        saw, check = r["saw"], r["check"] if r["kind"] == "finding" else "io_ground"
        hit = [f for f in today[r["slug"]].get("findings", ()) if f["check"] == check and f["title"] == saw["title"]]
        if r["kind"] == "finding":
            hit = [f for f in hit if names(saw, f) and f["explanation"] == saw["explanation"]]
        else:
            hit = [f for f in hit if any(abs(x - saw["at"][0]) + abs(y - saw["at"][1]) < 0.01 for x, y in f["vias"])]
        if len(hit) == 1:
            out[r["slug"]][r["item"]] = {k: hit[0][k] for k in ("id", "nets", "refs", "asks")}
        else:
            bad.append((r["slug"], r["item"], saw["title"], len(hit)))
    IDS.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
    print(sum(map(len, out.values())), "identities recorded;", len(bad), "rows without one:", *bad, sep="\n  ")
    return 1 if bad else 0


def table(rows: list[dict]) -> None:
    n = collections.Counter((r["kind"] if r["kind"] != "finding" else r["check"], r["verdict"], r["state"]) for r in rows)
    print(f"\n{'check':14s} {'verdict':19s} {'rows':>5s}" + "".join(f" {s:>11s}" for s in STATES))
    for c, v in sorted({k[:2] for k in n}):
        print(f"{c:14s} {v:19s} {sum(n[c, v, s] for s in STATES):5d}" + "".join(f" {n[c, v, s] or '.':>11}" for s in STATES))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("slugs", nargs="*")
    ap.add_argument("--tool", default=str(ROOT), help="folder that holds the emc_advisor/ to test")
    ap.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "emc-blind-boards"))
    ap.add_argument("-j", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--rows", action="store_true", help="also print every row and what is said today")
    ap.add_argument("--json", help="write every row with its state, and today's main lists, to this file")
    ap.add_argument("--record", action="store_true", help="write ids.json; only with the code that was graded")
    a = ap.parse_args()
    t0, tree, cache = time.time(), str(pathlib.Path(a.tool).resolve()), pathlib.Path(a.cache).resolve()
    if not (pathlib.Path(tree) / "emc_advisor").is_dir():
        ap.error(f"no emc_advisor/ in {tree}")
    if cache.is_relative_to(ROOT):
        ap.error("the cache must lie outside the repository: many of these boards have no licence")
    boards = {r["slug"]: r["url"] for r in csv.DictReader(open(HERE / "boards.tsv"), delimiter="\t") if not a.slugs or r["slug"] in a.slugs}
    rows, sha = [r for r in graded() if r["slug"] in boards], recorded()
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        got = dict(zip(boards, pool.map(lambda s: fetch(s, boards[s], sha.get(s), cache), boards)))
    t1 = time.time()
    keep = cache / "results" / code_key(tree)
    keep.mkdir(parents=True, exist_ok=True)
    today = {s: {"slug": s, "error": why} for s, (_, why) in got.items() if why}
    order = sorted((s for s in got if not got[s][1]), key=lambda s: -os.path.getsize(got[s][0]))  # the largest first, so that none is left for the end
    with concurrent.futures.ProcessPoolExecutor(a.j, mp_context=multiprocessing.get_context("spawn"), initializer=use, initargs=(tree,), max_tasks_per_child=1) as pool:
        for s, job in {s: pool.submit(run, s, got[s][0], str(keep / f"{s}.json")) for s in order}.items():
            try:
                today[s] = job.result()
            except Exception as e:
                today[s] = {"slug": s, "error": f"the run ended without a result: {type(e).__name__}"}
    git = lambda *c: subprocess.run(["git", "-C", tree, *c], capture_output=True, text=True).stdout.strip()  # noqa: E731
    print(f"tool {git('rev-parse', '--short', 'HEAD')}{' with uncommitted changes' if git('status', '--porcelain', 'emc_advisor') else ''}; {len(order)} of {len(boards)} boards; "
          f"fetching {t1 - t0:.0f} s, reading {time.time() - t1:.0f} s")
    for s, d in sorted(today.items()):
        for e in [d["error"]] if "error" in d else d["errors"]:
            print(f"!! {s}: {e}")
    if a.record:
        return record(rows, today)
    ids = json.load(open(IDS))
    for r in rows:
        r["state"], r["today"] = became(r, today[r["slug"]], ids)
    table(rows)
    if a.rows:
        for r in sorted(rows, key=lambda r: (r["check"] or r["kind"], r["verdict"], r["state"], r["slug"])):
            print(f"\n{r['state']}: {r['slug']} {r['item']} [{r['check'] or r['kind']}] {r['verdict']}, fix {r['fix_verdict']}\n    then: {r['saw']['title'] or r['saw']['explanation']}\n    now:  {r['today']}")
    if blank := [r for r in rows if r["state"] in ("not matched", "not read")]:
        print()
        for r in blank:
            print(f"{r['state']}: {r['slug']} {r['item']} [{r['check'] or r['kind']}] {r['saw']['title']}: {r['today']}")
    mine = [f for d in today.values() for f in d.get("findings", ()) if f["list"] == "main" and not f["merged_into"]]
    print(f"\nmain lists today: {len(mine)} entries on {sum('findings' in d for d in today.values())} boards; the graded ones were {sum(r['kind'] == 'finding' for r in rows)}")
    if a.json:
        pathlib.Path(a.json).write_text(json.dumps({"rows": rows, "boards": today}, indent=1, ensure_ascii=False))

    harm = lambda r: "harmful" in (r["fix_verdict"], r["hidden_fix_verdict"])  # noqa: E731
    told = [r for r in rows if r["state"] not in ("not matched", "not read")]
    line = []
    for what, own in (("findings", lambda r: r["kind"] == "finding"), ("connector vias", lambda r: r["kind"] == "connector_via"), ("ESD places", lambda r: r["kind"] == "esd_place")):
        bad, act = [r for r in told if own(r) and (r["verdict"] in WRONG or harm(r))], [r for r in told if own(r) and r["verdict"] in ACT]
        left, stay = sum(r["state"] not in LISTED for r in bad), sum(r["state"] in LISTED for r in act)
        line.append(f"{what}: {left} of {len(bad)} wrong or harmful left, {sum(r['state'] in ('changed', 'question') for r in bad)} more reworded; {stay} of {len(act)} worth acting on stayed")
    print(f"SUMMARY {'; '.join(line)}; {len(rows) - len(told)} of {len(rows)} rows not matched or not read; {time.time() - t0:.0f} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
