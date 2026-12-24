"""Blind round, part 2: fetch the boards of this part, record them, run the tool's report on each.

    python fetch_and_report.py LIST.tsv PART WORK [-j N]

Boards go to WORK/boards/<slug>/ (never into the repository); WORK/download.tsv records sha256, size and file version, or why a
board was skipped. The reports go to WORK/reports/<slug>.txt (report --all --held) and .json, with run time and crashes in
WORK/reports/runs.tsv. Board files are data: nothing in them is executed; the tool is started with python -I from WORK."""
import concurrent.futures, csv, hashlib, pathlib, re, subprocess, sys, time, urllib.error, urllib.parse, urllib.request

LIST, PART, WORK = pathlib.Path(sys.argv[1]), int(sys.argv[2]), pathlib.Path(sys.argv[3])
JOBS = int(sys.argv[sys.argv.index("-j") + 1]) if "-j" in sys.argv else 4
rows = [r for i, r in enumerate(csv.DictReader(open(LIST), delimiter="\t")) if i % 4 == PART - 1]


def get(url, path):
    for n in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "board-check"}), timeout=90) as r:
                path.write_bytes(r.read())
                return ""
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return "404 not found"
            err = f"HTTP {e.code}"
        except OSError as e:
            err = f"{type(e).__name__}: {e}"
        time.sleep(2 ** n)
    return err


def fetch(r):
    d = WORK / "boards" / r["slug"]
    d.mkdir(parents=True, exist_ok=True)
    name = urllib.parse.unquote(r["url"].split("?")[0].rsplit("/", 1)[1])
    pcb = d / name
    rec = {"slug": r["slug"], "url": r["url"], "file": name, "sha256": "", "size": "", "version": "", "listed_version": r["KiCad file version"], "listed_size": r["size in bytes"], "project_files": "", "skipped": ""}
    if not pcb.exists() and (why := get(r["url"], pcb)):
        rec["skipped"] = f"not fetched: {why}"
        return rec
    data = pcb.read_bytes()
    rec["sha256"], rec["size"] = hashlib.sha256(data).hexdigest(), len(data)
    m = re.search(rb"\(version\s+(\d+)\)", data[:4000])
    rec["version"] = m.group(1).decode() if m else ""
    if not data.lstrip().startswith(b"(kicad_pcb") or not m:
        rec["skipped"] = "not a KiCad board file"
    got = []
    for e in (".kicad_pro", ".kicad_dru"):  # as cloud/check_boards.py does: the project's own rules, if it has them
        p = pcb.with_suffix(e)
        if p.exists() or not get(r["url"].split("?")[0][:-10] + e, p):
            got.append(e)
    rec["project_files"] = " ".join(got)
    return rec


def report(rec):
    pcb = WORK / "boards" / rec["slug"] / rec["file"]
    out = WORK / "reports"
    t0, run = time.time(), {"slug": rec["slug"], "seconds": "", "state": "ok", "why": ""}
    for flags, ext in ((["--all", "--held"], ".txt"), (["--json"], ".json")):
        try:
            p = subprocess.run([sys.executable, "-I", "-m", "emc_advisor", "report", str(pcb), *flags], capture_output=True, text=True, timeout=3600, cwd=WORK)
        except subprocess.TimeoutExpired:
            run["state"], run["why"] = "timeout", "more than 3600 s"
            break
        (out / (rec["slug"] + ext)).write_text(p.stdout)
        if p.returncode:
            run["state"], run["why"] = "crashed", p.stderr.strip().splitlines()[-1][:300] if p.stderr.strip() else f"exit code {p.returncode}"
            (out / (rec["slug"] + ".err")).write_text(p.stderr)
            break
        if ext == ".txt":
            run["seconds"] = round(time.time() - t0, 1)
            if "\n!! " in p.stdout:
                run["state"], run["why"] = "a check crashed", "; ".join(l[3:120] for l in p.stdout.splitlines() if l.startswith("!! "))
    return run


def table(path, recs):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, list(recs[0]), delimiter="\t")
        w.writeheader()
        w.writerows(recs)


if __name__ == "__main__":
    (WORK / "reports").mkdir(parents=True, exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(JOBS) as pool:
        recs = list(pool.map(fetch, rows))
        table(WORK / "download.tsv", recs)
        print(len(recs), "boards;", sum(not r["skipped"] for r in recs), "fetched and readable")
        runs = list(pool.map(report, [r for r in recs if not r["skipped"]]))
    table(WORK / "reports" / "runs.tsv", runs)
    for r in runs:
        print(f"{r['state']:16} {r['slug']:36} {r['seconds']} s  {r['why']}")
