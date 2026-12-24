"""fetch.py BOARDS.tsv PART OUT_DIR RECORD.tsv: download one part's boards with their project and rules files. Board files are only stored."""
import csv, hashlib, pathlib, re, sys, time, urllib.error, urllib.parse, urllib.request
tsv, part, out, record = sys.argv[1], int(sys.argv[2]), pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[4])
rows = [r for i, r in enumerate(csv.DictReader(open(tsv), delimiter="\t")) if i % 4 == part - 1]
def get(url):
    err = None
    for n in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "board-check"}), timeout=90) as r:
                return r.read(), ""
        except urllib.error.HTTPError as e:
            if e.code == 404: return None, "404"
            err = e
        except OSError as e:
            err = e
        time.sleep(2 ** n)
    return None, f"{type(err).__name__}: {err}"
with record.open("w") as fh:
    fh.write("slug\tfile\tsha256\tbytes\tlisted bytes\tKiCad file version\tlisted version\tproject files\tstate\treason\n")
    for r in rows:
        url = r["url"]
        name = urllib.parse.unquote(url.split("?")[0].rsplit("/", 1)[1])
        d = out / r["slug"]; d.mkdir(parents=True, exist_ok=True)
        data, why = get(url)
        if data is None:
            fh.write(f"{r['slug']}\t{name}\t\t\t{r['size in bytes']}\t\t{r['KiCad file version']}\t\tnot fetched\t{why}\n"); continue
        (d / name).write_bytes(data)
        m = re.search(rb"\(version\s+(\d+)\)", data[:2000])
        extra = []
        for e in (".kicad_pro", ".kicad_dru"):
            more, _ = get(url.split("?")[0][:-10] + e)
            if more is not None:
                (d / name).with_suffix(e).write_bytes(more); extra.append(e)
        state = "fetched" if m else "fetched, no version found"
        fh.write(f"{r['slug']}\t{name}\t{hashlib.sha256(data).hexdigest()}\t{len(data)}\t{r['size in bytes']}\t{m[1].decode() if m else ''}\t{r['KiCad file version']}\t{' '.join(extra)}\t{state}\t\n")
        print(r["slug"], len(data), state, flush=True)
