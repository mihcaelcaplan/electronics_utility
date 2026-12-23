"""No KiCad outlives the advisor: at every kind of end, and after a crash at the next start. ``FAKE`` plays kicad-cli."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from emc_advisor import kicad_run

from .test_kicad_run import FAKE, _gone

ADVISOR = """
import os, sys, threading, time
from pathlib import Path
from emc_advisor import kicad_run

def check():
    with kicad_run.folder("emc-drc-") as d:
        (Path(d) / "x.kicad_pcb").write_text("")
        kicad_run.run([sys.argv[1], *os.environ.get("RUNS", "pcb drc").split(), d + "/x.kicad_pcb"], 600)

threading.Thread(target=check, daemon=True).start()
if sys.argv[2] == "serve":
    from emc_advisor import server
    server.run(None, port=int(sys.argv[3]))
else:
    sys.stdin.readline()  # then it ends by itself
"""


def _alive(pids) -> list[int]:
    out = []
    for p in pids:
        try:
            os.kill(p, 0)
            out.append(p)
        except ProcessLookupError:
            pass
    return out


@pytest.fixture()
def advisor(tmp_path, monkeypatch):
    """Starts an advisor of its own with a check that never finishes. Gives the process and its KiCad's two pids."""
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    every, pids = [], []

    def start(*how):
        d = tmp_path / str(len(every))
        d.mkdir()
        log, cli = d / "pids", d / "kicad-cli"
        cli.write_text(FAKE % log)
        cli.chmod(0o755)
        p = subprocess.Popen([sys.executable, "-c", ADVISOR, str(cli), *how], stdin=subprocess.PIPE, cwd=Path(__file__).parents[1], env={**os.environ, "TMPDIR": str(temp)})
        every.append(p)
        until = time.time() + 15
        while time.time() < until and not (log.exists() and len(log.read_text().split()) == 2 and list(temp.glob(f"*/.emc-run-{log.read_text().split()[0]}.json"))):
            time.sleep(0.01)
        mine = [int(x) for x in log.read_text().split()]
        pids.extend(mine)
        return p, mine

    start.temp = temp
    yield start
    for p in every:
        p.kill()
        p.wait()
        p.stdin.close()
    for x in _alive(pids):
        os.kill(x, signal.SIGKILL)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_signal_ends_the_servers_kicad_and_its_folder(advisor, sig):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p, pids = advisor("serve", str(port))
    for _ in range(1000):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.01)
    assert len(_alive(pids)) == 2
    p.send_signal(sig)
    p.wait(10)
    assert _gone(lambda: _alive(pids)) and os.listdir(advisor.temp) == []


def test_a_normal_end_leaves_nothing(advisor):
    p, pids = advisor("wait")
    p.communicate(b"\n", timeout=10)
    assert p.returncode == 0 and _gone(lambda: _alive(pids)) and os.listdir(advisor.temp) == []


@pytest.mark.parametrize("runs", ["pcb drc", "sch erc", "sch export netlist"])
def test_the_next_start_ends_only_what_a_dead_advisor_left(advisor, monkeypatch, runs):
    monkeypatch.setenv("RUNS", runs)
    dead, left = advisor("wait")
    other, its = advisor("wait")
    assert kicad_run.sweep() == 0 and len(_alive([*left, *its])) == 4  # both advisors run
    dead.kill()
    dead.wait()
    assert len(_alive(left)) == 2
    note = next(advisor.temp.glob(f"*/.emc-run-{left[0]}.json"))
    was = note.read_text()
    for wrong in ({"pid": left[0], "at": time.time() - 100}, {"pid": its[0], "at": time.time()}, {"pid": os.getpid(), "at": time.time()}, {}):
        note.write_text(json.dumps(wrong))  # another start time, or a process of someone else
        assert kicad_run.sweep() == 0 and len(_alive([*left, *its])) == 4 and note.exists()
    note.write_text(was)
    assert kicad_run.sweep() == 1
    assert _gone(lambda: _alive(left)) and not note.parent.exists()
    assert len(_alive(its)) == 2 and len(os.listdir(advisor.temp)) == 1  # the other advisor's check goes on
