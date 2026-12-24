"""The tool's report on each fetched board, as text and as JSON: results/reports/<slug>.txt and .json, and reports.tsv with exit code and seconds.

    python run_reports.py WORK [JOBS]"""
import concurrent.futures, csv, pathlib, subprocess, sys, time

S, JOBS = pathlib.Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 3
out = S / "results" / "reports"
out.mkdir(parents=True, exist_ok=True)
rows = [r for r in csv.DictReader(open(S / "download.tsv"), delimiter="\t") if r["state"] == "fetched"]


def one(r):
    board, got = S / "boards" / r["slug"] / r["file"], [r["slug"]]
    for kind, more in (("txt", []), ("json", ["--json"])):
        t = time.time()
        try:
            p = subprocess.run([sys.executable, "-m", "emc_advisor", "report", str(board), "--all", "--held", *more], capture_output=True, text=True, timeout=3600, cwd=S / "results")
            code, said, err = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired:
            code, said, err = "timeout", "", "no end after an hour"
        (out / f"{r['slug']}.{kind}").write_text(said)
        if err.strip():
            (out / f"{r['slug']}.{kind}.stderr").write_text(err)
        got += [code, round(time.time() - t, 1), "Traceback" in err or "Traceback" in said]
    print(got, flush=True)
    return got


with concurrent.futures.ThreadPoolExecutor(JOBS) as pool:
    done = list(pool.map(one, rows))
with open(S / "results" / "reports.tsv", "w", newline="") as f:
    w = csv.writer(f, delimiter="\t")
    w.writerow(["slug", "text_exit", "text_seconds", "text_traceback", "json_exit", "json_seconds", "json_traceback"])
    w.writerows(done)
