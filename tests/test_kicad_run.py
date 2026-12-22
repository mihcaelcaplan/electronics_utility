"""KiCad as a child process: how long it may take, stopping it, and what is left behind. ``FAKE`` plays kicad-cli."""

from __future__ import annotations

import glob
import os
import tempfile
import threading
import time
from pathlib import Path

import pytest

from emc_advisor import drc, fab_rules, kicad_run

from .test_core import BOARD

# like kicad-cli, but it starts a child of its own, says so, and then hangs
FAKE = """#!/bin/sh
[ "$1" = version ] && echo 9.0.1 && exit 0
sleep 300 &
echo "$$ $!" >> "%s"
wait
"""


@pytest.fixture()
def fake(tmp_path, monkeypatch):
    """A KiCad that never finishes. Yields a function that lists the processes it started that still run."""
    log, cli = tmp_path / "pids", tmp_path / "kicad-cli"
    cli.write_text(FAKE % log)
    cli.chmod(0o755)
    monkeypatch.setattr(drc, "kicad_cli", lambda: str(cli))
    monkeypatch.setattr(fab_rules, "kicad_cli", lambda: str(cli))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()

    def alive(started: int = 0) -> list[int]:
        for _ in range(500):
            pids = [int(p) for p in log.read_text().split()] if log.exists() else []
            if len(pids) >= started:
                break
            time.sleep(0.01)
        out = []
        for p in pids:
            try:
                os.kill(p, 0)
                out.append(p)
            except ProcessLookupError:
                pass
        return out

    return alive


def _gone(alive, left: int = 0) -> bool:
    """A killed child is still listed until the system clears it away, up to 2 s on Linux, and longer on a busy computer."""
    for _ in range(1000):
        if len(alive()) <= left:
            return True
        time.sleep(0.01)
    return False


@pytest.mark.parametrize("build", [None, "jlcpcb-4l-1oz"])
def test_stopping_ends_kicad_and_its_children_and_leaves_no_files(tmp_path, fake, build):
    from .test_fab_server import four

    p = tmp_path / "t.kicad_pcb"
    p.write_text(four(BOARD))
    run, got = kicad_run.Run(), []

    def check():
        try:
            with run:
                drc._copy_and_run(p, p.read_text(), build)
        except Exception as e:
            got.append(e)

    t = threading.Thread(target=check)
    t.start()
    n = 3 if build else 1  # the project's rules, the fab's limits and its notes
    assert len(fake(2 * n)) == 2 * n and len(run.view()["now"]) == n
    assert glob.glob(str(tmp_path / "tmp" / "emc-*"))
    run.stop("you stopped it")
    t.join(10)
    assert not t.is_alive() and isinstance(got[0], drc.DrcUnavailable) and "you stopped it" in str(got[0])
    assert _gone(fake) and os.listdir(tmp_path / "tmp") == []


def test_a_stopped_run_starts_nothing_more(tmp_path, fake):
    with kicad_run.Run() as run:
        run.stop("enough")
        with pytest.raises(kicad_run.Stopped):
            kicad_run.run([drc.kicad_cli()], 5)
    assert fake() == []


def test_a_time_limit_ends_kicad_and_its_children_too(tmp_path, fake):
    p = tmp_path / "t.kicad_pcb"
    p.write_text(BOARD)
    with pytest.raises(drc.DrcUnavailable, match="did not finish within"):
        drc.run_drc(p, timeout=0.5)
    assert _gone(fake)
    with pytest.raises(fab_rules.FabCheckUnavailable, match="did not finish within"):
        fab_rules._run_cli(p, 0.5)
    assert _gone(fake)


@pytest.mark.parametrize("end", ["kill -SEGV $$", "exit 3"])
def test_a_crash_after_the_report_was_written_is_no_result(tmp_path, monkeypatch, end):
    cli = tmp_path / "kicad-cli"
    cli.write_text('#!/bin/sh\nfor a; do [ "$o" = -o ] && f="$a"; o="$a"; done\necho \'{"violations": [], "unconnected_items": []}\' > "$f"\n' + end + "\n")
    cli.chmod(0o755)
    monkeypatch.setattr(drc, "kicad_cli", lambda: str(cli))
    monkeypatch.setattr(fab_rules, "kicad_cli", lambda: str(cli))
    p = tmp_path / "t.kicad_pcb"
    p.write_text(BOARD)
    with pytest.raises(drc.DrcUnavailable, match="failed"):
        drc.run_drc(p)
    with pytest.raises(fab_rules.FabCheckUnavailable, match="failed"):
        fab_rules._run_cli(p)


def test_one_checks_stop_does_not_touch_another(tmp_path, fake):
    a, b = kicad_run.Run(), kicad_run.Run()

    def check(run):
        try:
            with run:
                kicad_run.run([drc.kicad_cli()], 60)
        except kicad_run.Stopped:
            pass

    ts = [threading.Thread(target=check, args=(r,)) for r in (a, b)]
    [t.start() for t in ts]
    assert len(fake(4)) == 4
    a.stop("x")
    ts[0].join(10)
    assert not ts[0].is_alive() and _gone(fake, 2) and ts[1].is_alive() and len(fake()) == 2
    b.stop("x")
    ts[1].join(10)
    assert _gone(fake)
