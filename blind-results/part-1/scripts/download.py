"""Fetch the boards of one part of cloud/blind/boards.tsv into a work folder, each in a folder of its own with its project and rules files if
there are any. Writes download.tsv: slug, state, reason, sha256, bytes, KiCad file version, file. Board files are data: nothing in them is run.

    python3 -I download.py LIST PART OUT"""
import csv, hashlib, pathlib, re, sys, time, urllib.error, urllib.parse, urllib.request

LIST, PART, OUT = sys.argv[1], int(sys.argv[2]), pathlib.Path(sys.argv[3])


def fetch(url):
    err = None
    for n in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "board-check"}), timeout=90) as r:
                return r.read(), ""
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return None, f"HTTP {e.code}"
            err = f"HTTP {e.code}"
        except OSError as e:
            err = f"{type(e).__name__}: {e}"
        time.sleep(2 ** n)
    return None, err


rows = [r for i, r in enumerate(csv.DictReader(open(LIST), delimiter="\t")) if i % 4 == PART - 1]
out = []
for r in rows:
    slug, url = r["slug"], r["url"]
    d = OUT / slug
    d.mkdir(parents=True, exist_ok=True)
    name = urllib.parse.unquote(url.split("?")[0].rsplit("/", 1)[1])
    data, why = fetch(url)
    if data is None:
        out.append([slug, "skipped", f"could not be fetched ({why})", "", "", "", ""])
        continue
    head = data[:4000].decode("utf-8", "replace")
    version = (re.search(r"\(version\s+(\d+)\)", head) or [None, ""])[1]
    if not head.lstrip().startswith("(kicad_pcb"):
        out.append([slug, "skipped", "not a KiCad board file (it does not begin with (kicad_pcb)", hashlib.sha256(data).hexdigest(), len(data), version, name])
        continue
    (d / name).write_bytes(data)
    extra = []
    for ext in (".kicad_pro", ".kicad_dru"):
        more, _ = fetch(url.split("?")[0][:-len(".kicad_pcb")] + ext)
        if more is not None:
            (d / name).with_suffix(ext).write_bytes(more)
            extra.append(ext)
    note = ("size differs from the list: " + r["size in bytes"]) if str(len(data)) != r["size in bytes"].strip() else ""
    note += ("; " if note else "") + ("version differs from the list: " + r["KiCad file version"] if version != r["KiCad file version"].strip() else "")
    out.append([slug, "fetched", (note + "; with " + " ".join(extra)).strip("; ") if extra or note else "", hashlib.sha256(data).hexdigest(), len(data), version, name])
    print(out[-1][:3], flush=True)
with open(OUT.parent / "download.tsv", "w", newline="") as f:
    w = csv.writer(f, delimiter="\t")
    w.writerow(["slug", "state", "note", "sha256", "bytes", "kicad_file_version", "file"])
    w.writerows(out)
print(len(out), "boards,", sum(o[1] == "fetched" for o in out), "fetched")
