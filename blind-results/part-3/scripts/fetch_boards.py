"""fetch_boards.py LIST.tsv PART WORK OUT.tsv: download one part of the blind list, record sha256, size and KiCad file version.

Rows whose number modulo 4 equals PART - 1 (first data row is row 0). Each board goes to WORK/<slug>/<file name>, with the project and
rules files beside it if they exist. Nothing from a board is executed. A board that cannot be fetched or read is skipped with the reason."""
import csv, hashlib, re, sys, time, urllib.error, urllib.parse, urllib.request
from pathlib import Path

lst, part, work, out = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]


def fetch(url):
    err = None
    for n in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "board-check"}), timeout=90) as r:
                return r.read(), ""
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None, "404"
            err = f"HTTP {e.code}"
        except OSError as e:
            err = f"{type(e).__name__}: {e}"
        time.sleep(2 ** n)
    return None, err


rows = [r for i, r in enumerate(csv.DictReader(open(lst), delimiter="\t")) if i % 4 == part - 1]
with open(out, "w", newline="") as f:
    w = csv.writer(f, delimiter="\t", lineterminator="\n")
    w.writerow(["slug", "state", "reason", "file", "sha256", "bytes", "bytes in list", "KiCad file version", "version in list", "generator", "project files", "built", "url"])
    for r in rows:
        url = r["url"]
        name = urllib.parse.unquote(url.split("?")[0].rsplit("/", 1)[1])
        folder = work / r["slug"]
        folder.mkdir(parents=True, exist_ok=True)
        data, err = fetch(url)
        if data is None:
            w.writerow([r["slug"], "skipped", f"not fetched: {err}", name, "", "", r["size in bytes"], "", r["KiCad file version"], "", "", r["built"], url])
            print("skipped", r["slug"], err, flush=True)
            continue
        (folder / name).write_bytes(data)
        head = data[:4000].decode("utf-8", "replace")
        ver = re.search(r"\(version\s+(\d+)\)", head)
        gen = re.search(r'\(generator_version\s+"?([^")]+)', head)
        state, why = ("read", "") if head.lstrip().startswith("(kicad_pcb") and ver else ("skipped", "not a KiCad board file")
        got = []
        for ext in (".kicad_pro", ".kicad_dru"):
            d, _ = fetch(url.split("?")[0][:-10] + ext)
            if d is not None:
                (folder / name).with_suffix(ext).write_bytes(d)
                got.append(ext)
        w.writerow([r["slug"], state, why, name, hashlib.sha256(data).hexdigest(), len(data), r["size in bytes"], ver.group(1) if ver else "", r["KiCad file version"], gen.group(1) if gen else "", " ".join(got), r["built"], url])
        print(state, r["slug"], len(data), ver.group(1) if ver else "?", flush=True)
