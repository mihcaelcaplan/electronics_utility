"""Blind round: the written-board check of cloud/check_boards.py on the boards of WORK/download.tsv.

    python kicad_check.py REPO WORK [-j N]

Uses check_boards.check as it is (the tool writes its fixes to a copy, KiCad checks the copy against the original); only the list of
boards comes from the download record of this round. One JSON per board in WORK/kicad/."""
import collections, concurrent.futures, csv, json, pathlib, sys

REPO, WORK = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
sys.path.insert(0, str(REPO / "cloud"))
import check_boards as cb  # noqa: E402

if __name__ == "__main__":
    jobs = int(sys.argv[sys.argv.index("-j") + 1]) if "-j" in sys.argv else cb.room()
    out = WORK / "kicad"
    out.mkdir(exist_ok=True)
    rows = [r for r in csv.DictReader(open(WORK / "download.tsv"), delimiter="\t") if not r["skipped"]]
    todo = [r for r in rows if not (out / f"{r['slug']}.json").exists()]
    seats = cb.Seats(jobs)
    with concurrent.futures.ThreadPoolExecutor(jobs + 1) as pool, concurrent.futures.ThreadPoolExecutor(2 * jobs + 2) as kicads:
        list(pool.map(lambda x: cb.check(x, out, seats, kicads), todo))
    done = [json.loads((out / f"{r['slug']}.json").read_text()) for r in rows]
    print(len(done), "boards:", dict(collections.Counter(d["state"] for d in done)))
