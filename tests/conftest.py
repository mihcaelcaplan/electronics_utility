"""One real server (``python -m emc_advisor serve``) for all tests, talked to over HTTP as the page does.

KiCad is reached through ``KICAD_CLI``: a small program that is told by a file how to behave, so that one server can
meet a KiCad that crashes, hangs or lies as well as the real one. The editor's API is pointed at a socket that does not
exist: no test can touch a KiCad that is running on this computer.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from emc_advisor import kicad_run

# The tests start KiCad themselves too, and servers that start it: all of them work on the copy of the settings, never on the user's own
os.environ.setdefault("KICAD_CONFIG_HOME", kicad_run.kicad_env()["KICAD_CONFIG_HOME"])

REAL = shutil.which("kicad-cli") or next((str(p) for p in Path("/Applications").glob("KiCad*/KiCad.app/Contents/MacOS/kicad-cli")), "")
FRAMEWORKS = Path(REAL).resolve().parent.parent / "Frameworks"


def _kicad_python() -> Path | None:
    """The Python that can load boards: on macOS in the app, on Linux the ``python3`` beside kicad-cli or the system's, if it has KiCad's module
    in the same version."""
    if not REAL or sys.platform == "darwin":
        p = FRAMEWORKS / "Python.framework/Versions/Current/bin/python3"
        return p if REAL and p.exists() else None
    mine = subprocess.run([REAL, "version"], capture_output=True, text=True).stdout.strip()
    for p in (Path(REAL).parent / "python3", Path(REAL).resolve().parent / "python3", Path("/usr/bin/python3"), Path(shutil.which("python3") or "/none")):
        if p.exists() and mine and mine in subprocess.run([str(p), "-I", "-c", "import pcbnew; print(pcbnew.GetBuildVersion())"], capture_output=True, text=True).stdout:
            return p
    return None


KICAD_PYTHON = _kicad_python()
FAKE = """#!{python}
import json, os, sys, time
how = open({mode!r}).read().strip()
if how.startswith("real, but first ") and sys.argv[1:] != ["version"]:  # someone saves another board over this one
    new, board = how[len("real, but first "):].split(" -> ")
    open(board, "w").write(open(new).read())
if how == "real, then crash" and "-o" in sys.argv:
    import subprocess
    subprocess.run([{real!r}, *sys.argv[1:]])
    os.abort()
if how.startswith("real, one gap more than ") and "drc" in sys.argv:  # once anything was added, a net has one open connection more
    import subprocess
    out, code = sys.argv[sys.argv.index("-o") + 1], subprocess.run([{real!r}, *sys.argv[1:]]).returncode
    if open(sys.argv[-1]).read().count("(via") > open(how[len("real, one gap more than "):]).read().count("(via"):
        got = json.load(open(out))
        got["unconnected_items"] += got["unconnected_items"][:1]
        json.dump(got, open(out, "w"))
    sys.exit(code)
if how == "real, of another version" and sys.argv[1:] == ["version"]:  # than the Python on this computer, which is then of no use
    print("9.0.98"); sys.exit(0)
if how.startswith("real"):
    os.execv({real!r}, [{real!r}, *sys.argv[1:]])
if sys.argv[1:] == ["version"]:
    print("9.0.1"); sys.exit(0)
out = sys.argv[sys.argv.index("-o") + 1] if "-o" in sys.argv else None
clean = json.dumps({{"violations": [], "unconnected_items": [], "schematic_parity": []}})
if how == "hangs":
    time.sleep(300)
if how == "garbage":
    open(out, "w").write(clean[:20])
if how in ("clean", "crash after report"):
    open(out, "w").write(clean)
sys.exit(0 if how in ("clean", "garbage", "nothing") else 1)
"""


class App:
    def __init__(self, url: str, mode: Path):
        self.url, self.mode = url, mode

    def call(self, method: str, path: str, body=None, headers=None) -> tuple[int, dict]:
        req = urllib.request.Request(self.url + path, None if body is None else json.dumps(body).encode(), {"Content-Type": "application/json", **(headers or {})}, method=method)
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                code, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            code, raw = e.code, e.read()
        try:
            return code, json.loads(raw)
        except ValueError:
            return code, {"raw": raw}

    def kicad(self, how: str) -> None:
        self.mode.write_text(how)

    def ok(self, method: str, path: str, body=None) -> dict:
        code, got = self.call(method, path, body)
        assert code == 200, f"{path}: {code} {got}"
        return got

    def open(self, board: Path) -> dict:
        return self.ok("POST", "/api/open", {"path": str(board)})

    def checked(self, most: float = 600) -> dict:
        """The analysis once KiCad's check of the fixes and moves on offer has ended, however it ended."""
        end = time.time() + most
        while time.time() < end:
            moves = self.ok("GET", "/api/moves")["moves"]
            if self.ok("GET", "/api/status")["check"]["state"] not in ("running", "idle") and not any(m["drc"] == "pending" for m in moves):
                return self.ok("GET", "/api/analysis")
            time.sleep(0.05)
        raise AssertionError("the check did not end")

    def accept(self, board: Path, *checks: str) -> dict:
        """Open a board and take the fixes of these checks into the batch once KiCad has passed them."""
        self.open(board)
        res = self.checked()
        for c in checks:
            f = finding(res, c)
            assert f["preview"]["drc"] == "passed", f["preview"].get("rules")
            self.ok("POST", "/api/decide", {"id": f["id"], "action": "accept"})
        return res


ROOT = hasattr(os, "geteuid") and os.geteuid() == 0  # whom no file mode keeps out


@contextlib.contextmanager
def locked(path: Path):
    """Nobody can write this file, or anything new into this folder, not even root on Linux: "locked" in the Finder, ``chattr +i`` there."""
    if hasattr(os, "chflags"):
        change = lambda on: os.chflags(path, stat.UF_IMMUTABLE if on else 0)  # noqa: E731
    else:
        change = lambda on: subprocess.run(["chattr", "+i" if on else "-i", str(path)], check=True, capture_output=True)  # noqa: E731
    try:
        change(True)
    except (OSError, subprocess.CalledProcessError) as e:
        pytest.skip(f"a file cannot be locked here: {e}")
    try:
        yield
    finally:
        change(False)


def finding(res: dict, check: str) -> dict:
    """The only finding of this check."""
    got = [f for f in res["findings"] if f["check"] == check]
    assert len(got) == 1, [f["title"] for f in res["findings"]]
    return got[0]


@contextlib.contextmanager
def serving(d: Path, python: bool = True):
    """A server of its own. ``python``: KiCad's own Python lies where it does in a real installation. Without it, let KiCad be "real, of
    another version" too: on Linux the tool also looks in the system."""
    mode, fake = d / "mode", d / "KiCad.app/Contents/MacOS/kicad-cli"
    fake.parent.mkdir(parents=True)
    if python and KICAD_PYTHON and sys.platform == "darwin":
        (fake.parent.parent / "Frameworks").symlink_to(FRAMEWORKS)
    elif python and KICAD_PYTHON:
        beside = fake.parent / "python3"
        beside.write_text(f'#!/bin/sh\nexec "{KICAD_PYTHON}" "$@"\n')
        beside.chmod(0o755)
    mode.write_text("nothing")
    fake.write_text(FAKE.format(python=sys.executable, mode=str(mode), real=REAL))
    fake.chmod(0o755)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "KICAD_CLI": str(fake), "KICAD_API_SOCKET": f"ipc://{d}/none.sock", "PYTHONPATH": str(Path(__file__).parent.parent)}
    log = open(d / "log", "w")
    p = subprocess.Popen([sys.executable, "-m", "emc_advisor", "serve", "--port", str(port)], env=env, stdout=log, stderr=log)
    try:
        app = App(f"http://127.0.0.1:{port}", mode)
        for _ in range(1200):
            try:
                app.call("GET", "/api/status")
                break
            except OSError:
                assert p.poll() is None, (d / "log").read_text()
                time.sleep(0.05)
        yield app
    finally:
        p.terminate()
        p.wait(20)


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    with serving(tmp_path_factory.mktemp("server")) as app:
        yield app


@pytest.fixture
def app(server):
    server.kicad("nothing")
    return server


@pytest.fixture
def kicad(server):
    if not REAL:
        pytest.skip("kicad-cli is not installed")
    server.kicad("real")
    return server


def refill(board: Path) -> None:
    """Let KiCad fill all pours again, as B does in its editor."""
    run = "import sys, pcbnew\nb = pcbnew.LoadBoard(sys.argv[1])\npcbnew.ZONE_FILLER(b).Fill(b.Zones())\npcbnew.SaveBoard(sys.argv[1], b)\n"
    subprocess.run([str(KICAD_PYTHON), "-I", "-c", run, str(board)], check=True, capture_output=True, timeout=120)


def drc(board: Path, *more: str) -> dict:
    """KiCad's own report on a board."""
    out = board.with_suffix(".report.json")
    subprocess.run([REAL, "pcb", "drc", "--format", "json", "--severity-all", *more, "-o", str(out), str(board)], check=True, capture_output=True, timeout=300)
    got = json.loads(out.read_text())
    out.unlink()
    return got
