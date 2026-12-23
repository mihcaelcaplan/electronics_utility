#!/usr/bin/env python3
"""How long the advisor takes to answer a save, for two versions of the tool in turn.

    python save_latency.py --old TREE --new TREE --board some.kicad_pcb [--saves 30] [--json out.json]

TREE is a folder that holds ``emc_advisor/``. Each version runs as a server of its own on a copy of the board. They take turns, one save
each, the first one changing every round, so whatever else the computer does hits both alike; the one whose turn it is not is frozen
(SIGSTOP). A save moves one part. The clock runs from
just before the file is written until the feed (GET /api/feed) has said something about that very version of the file.

Two situations:
  idle   the server has been quiet for a second: its search for open questions, up to a minute after a save, is over too
  after  1 to 4 s after the analysis of an earlier save is done, the same delay for both; that search is then under way

30 saves each take about an hour, most of it waiting for "idle". Mac and Linux.

Meanwhile GET /api/status is asked every second, as the page does; its times are printed too. KiCad is not used, even if it is there.
Only the standard library is needed here; ``--python`` is the interpreter that has what the tool needs (default: this one)."""

import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

NOBODY = 40.0  # seconds after which a save counts as not answered


def seconds_used(pid: int) -> float:
    """Processor time of a process so far."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            t = f.read().rsplit(")", 1)[1].split()
        return (int(t[11]) + int(t[12])) / os.sysconf("SC_CLK_TCK")
    except FileNotFoundError:
        out = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        s = 0.0
        for part in out.replace("-", ":").split(":"):
            s = s * 60 + float(part or 0)
        return s


class Advisor:
    def __init__(self, name: str, tree: Path, board: Path, python: str, work: Path):
        self.name, folder = name, work / name
        folder.mkdir()
        for e in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
            if (f := board.with_suffix(e)).exists():
                shutil.copy(f, folder)
        self.board = folder / board.name
        self.texts = two_versions(self.board.read_bytes())
        self.k = 0
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        env = {**os.environ, "PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1", "KICAD_CLI": str(work / "no-kicad")}
        self.log = open(folder / "server.log", "w")
        self.p = subprocess.Popen([python, "-m", "emc_advisor", "serve", "--port", str(self.port)], cwd=folder, env=env, stdout=self.log, stderr=self.log)
        for _ in range(600):
            try:
                self.get("/api/status")
                break
            except OSError:
                if self.p.poll() is not None:
                    raise SystemExit(f"{name}: the server ended: {(folder / 'server.log').read_text()[-2000:]}")
                time.sleep(0.1)
        self.ask("/api/open", {"path": str(self.board)})
        self.feed(-1, 0)
        self.status: list[float] = []

    def ask(self, path: str, body=None):
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", None if body is None else json.dumps(body).encode(), {"content-type": "application/json"})
        with urllib.request.urlopen(r, timeout=600) as f:
            return json.load(f)

    get = ask

    def feed(self, since: int, wait: float) -> dict:
        return self.get("/api/feed?" + urllib.parse.urlencode({"since": since, "wait": wait}))

    def freeze(self, on: bool) -> None:
        self.p.send_signal(signal.SIGSTOP if on else signal.SIGCONT)

    def quiet(self) -> None:
        """Until the file is analysed and the server does nothing for a second."""
        self.analysed()
        for _ in range(180):
            a = seconds_used(self.p.pid)
            time.sleep(1.0)
            if seconds_used(self.p.pid) - a < 0.05:
                return
        raise SystemExit(f"{self.name}: the server does not come to rest")

    def analysed(self) -> None:
        end = time.time() + 600
        while time.time() < end:
            f = self.feed(0, 1)
            if f["current"] and not f["settling"] and not self.get("/api/status")["stale"]:
                return
            time.sleep(0.1)
        raise SystemExit(f"{self.name}: the analysis does not end")

    def save(self) -> str:
        """The other version of the board. No two saves are alike, so an answer cannot be about an earlier one."""
        self.k += 1
        data = self.texts[self.k % 2] + b"\n" * (self.k // 2 % 50 + 1)
        self.board.write_bytes(data)
        return hashlib.sha1(data).hexdigest()[:8]

    def timed(self) -> float:
        last = self.feed(0, 0)["last"]
        done = threading.Event()

        def page():
            while not done.is_set():
                t = time.perf_counter()
                self.get("/api/status")
                self.status.append(time.perf_counter() - t)
                done.wait(1.0)
        other = threading.Thread(target=page, daemon=True)
        other.start()
        t = time.perf_counter()
        sha = self.save()
        try:
            while time.perf_counter() - t < NOBODY:
                f = self.feed(last, 10)
                if any(b["sha"] == sha for b in f["blocks"]):
                    return time.perf_counter() - t
                last = f["last"]
            return math.nan
        finally:
            done.set()
            other.join()


def two_versions(data: bytes) -> list[bytes]:
    """The board, and the board with one capacitor (else the first part) 2.5 mm aside."""
    text = data.decode()
    starts = [m.start() for m in re.finditer(r"\n\s*\((?:footprint|module) ", text)]
    if not starts:
        raise SystemExit("this board has no parts")
    blocks = [(a, b) for a, b in zip(starts, [*starts[1:], len(text)])]
    a, b = next((x for x in blocks if re.search(r'"?Reference"? "?C\d', text[slice(*x)])), blocks[0])
    m = re.search(r"\(at (-?[\d.]+)", text[a:b])
    i, j = a + m.start(1), a + m.end(1)
    return [text.rstrip().encode(), (text[:i] + f"{float(m[1]) + 2.5:g}" + text[j:]).rstrip().encode()]


def line(xs: list[float]) -> str:
    ok = sorted(x for x in xs if not math.isnan(x))
    if not ok:
        return "no answer at all"
    return f"median {statistics.median(ok):5.2f}   90th {ok[math.ceil(0.9 * len(ok)) - 1]:5.2f}   worst {ok[-1]:5.2f} s   ({len(ok)} saves" + (f", {len(xs) - len(ok)} NOT ANSWERED" if len(ok) < len(xs) else "") + ")"


def between(old: list[float], new: list[float], rnd: random.Random) -> str:
    """The median of new minus old in the same round, and the range it is in with 95 % (bootstrap)."""
    d = [n - o for o, n in zip(old, new) if not math.isnan(n - o)]
    if len(d) < 5:
        return "too few saves to compare"
    ms = sorted(statistics.median(rnd.choices(d, k=len(d))) for _ in range(4000))
    return f"{statistics.median(d):+.2f} s, 95 % range {ms[100]:+.2f} to {ms[-101]:+.2f}"


def main() -> None:
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--old", type=Path, required=True)
    a.add_argument("--new", type=Path, required=True)
    a.add_argument("--board", type=Path, required=True)
    a.add_argument("--saves", type=int, default=30, help="per version and situation")
    a.add_argument("--python", default=sys.executable)
    a.add_argument("--seed", type=int, default=1)
    a.add_argument("--json", type=Path)
    o = a.parse_args()
    for t in (o.old, o.new):
        if not (t / "emc_advisor").is_dir():
            raise SystemExit(f"there is no emc_advisor in {t}")
    rnd, out = random.Random(o.seed), {}
    with tempfile.TemporaryDirectory(prefix="save-latency-") as d:
        fake = Path(d) / "no-kicad"  # a KiCad that fails at once: without it the tool would look for the real one
        fake.write_text("#!/bin/sh\nexit 1\n")
        fake.chmod(0o755)
        both: list[Advisor] = []
        try:
            for name, tree in (("old", o.old), ("new", o.new)):
                both.append(Advisor(name, tree.resolve(), o.board.resolve(), o.python, Path(d).resolve()))
            for how in ("idle", "after"):
                got = {x.name: [] for x in both}
                for x in both:
                    x.status = []
                for i in range(o.saves):
                    delay = rnd.uniform(1, 4)
                    if how == "idle":
                        for x in both:  # both work at the same time here
                            x.quiet()
                    for x, y in (both, both[::-1])[i % 2], (both[::-1], both)[i % 2]:
                        x.freeze(False)
                        y.freeze(True)
                        if how == "after":
                            x.save()
                            x.analysed()
                            time.sleep(delay)
                        got[x.name].append(x.timed())
                    y.freeze(False)
                    print(f"{how} {i + 1}/{o.saves}: old {got['old'][-1]:.2f}  new {got['new'][-1]:.2f}", file=sys.stderr, flush=True)
                out[how] = {**got, "status": {x.name: x.status for x in both}}
        finally:
            for x in both:
                x.freeze(False)
                x.p.terminate()
            for x in both:
                try:
                    x.p.wait(20)
                except subprocess.TimeoutExpired:
                    x.p.kill()
                x.log.close()
    print(f"{o.board.name}, {os.cpu_count()} processors, load now {os.getloadavg()[0]:.1f}")
    for how, title in (("idle", "Computer idle"), ("after", "1 to 4 s after an analysis")):
        r = out[how]
        print(f"\n{title}: first answer to a save")
        for n in ("old", "new"):
            print(f"  {n}  {line(r[n])}")
        print(f"  new - old: {between(r['old'], r['new'], rnd)}")
        print("  /api/status meanwhile")
        for n in ("old", "new"):
            print(f"  {n}  {line(r['status'][n]).replace('saves', 'calls')}")
    if o.json:
        o.json.write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
