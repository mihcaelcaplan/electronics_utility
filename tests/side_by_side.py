"""Runs the tests in several processes at once, each with a server of its own (loaded by ``conftest.py``; nothing to install).

    pytest               as many side by side as the computer has room for
    pytest --jobs 1      one after the other, as always with --pdb, -s or only a few tests

The tests with KiCad take by far the longest, so they start first, and the quick ones fill what is left. A process gets its next test while
it works on the last one, so none waits. A test whose process dies counts as failed, and one that never reported does too."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading

import pytest

FEW = 4  # not worth the start of more processes


def pytest_addoption(parser):
    parser.addoption("--jobs", default="auto", help="how many processes run tests side by side: a number, or auto")
    parser.addoption("--takes-orders", default="", help="(for --jobs) the file descriptors to read from and to report to")


def room() -> int:
    """A test keeps a server and a kicad-cli busy, mostly in turns; beyond the real cores (half of what is counted on most) little is gained."""
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
    return max(1, int(min(cores if cores <= 4 else max(4, cores // 2), memory / 1.0)))


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session):
    o = session.config.option
    if o.takes_orders:
        orders, out = map(int, o.takes_orders.split(","))
        return _work(session, os.fdopen(orders), os.fdopen(out, "w"))
    n = room() if o.jobs == "auto" else int(o.jobs)
    if n < 2 or len(session.items) <= FEW or o.usepdb or o.collectonly or o.capture == "no" or session.testsfailed:
        return None  # pytest's own loop
    return _lead(session, min(n, len(session.items)))


def _work(session, orders, out) -> bool:
    """One of the processes: run what is named in ``orders``, always knowing the next one, so that shared fixtures stay up."""
    by_id = {i.nodeid: i for i in session.items}
    hook = session.config.hook

    class Tell:
        def pytest_runtest_logreport(self, report):
            print(json.dumps(hook.pytest_report_to_serializable(config=session.config, report=report)), file=out, flush=True)

    session.config.pluginmanager.register(Tell())
    line = lambda: by_id.get(orders.readline().rstrip("\n"))  # noqa: E731
    now = line()
    while now is not None:
        then = line()
        hook.pytest_runtest_protocol(item=now, nextitem=then)
        print(json.dumps({"done": now.nodeid}), file=out, flush=True)
        now = then
    return True


def _lead(session, n: int) -> bool:
    config = session.config
    todo = [i.nodeid for i in sorted(session.items, key=lambda i: i.get_closest_marker("kicad") is None)]
    where = {i.nodeid: i.location for i in session.items}
    said: queue.Queue = queue.Queue()
    workers = []
    try:
        for k in range(n):
            (r, w), (theirs, ours) = os.pipe(), os.pipe()
            p = subprocess.Popen([sys.executable, "-m", "pytest", *config.invocation_params.args, "--takes-orders", f"{theirs},{w}"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True, pass_fds=[theirs, w], cwd=config.invocation_params.dir)
            os.close(w)
            os.close(theirs)
            workers.append({"p": p, "orders": os.fdopen(ours, "w"), "has": [], "words": ""})
            threading.Thread(target=_listen, args=(k, r, said), daemon=True).start()
            threading.Thread(target=lambda x: x.update(words=x["p"].stdout.read()), args=(workers[k],), daemon=True).start()

        def give(k: int) -> None:
            w = workers[k]
            while len(w["has"]) < 2 and todo:
                w["has"].append(todo.pop(0))
                _tell(w, w["has"][-1])
            if not todo and not w["orders"].closed:
                with _broken():
                    w["orders"].close()

        for _ in range(2):  # the first test for each, then the second
            for w in workers:
                if todo:
                    w["has"].append(todo.pop(0))
                    _tell(w, w["has"][-1])
        for k in range(n):  # with nothing left to hand out, their input ends: a process with one test would wait for a second for ever
            give(k)
        left, running = {*where}, n
        while running:
            k, what = said.get()
            w = workers[k]
            if what is None:  # it ended; what it had not finished did not pass
                running -= 1
                w["p"].wait(60)
                if w["has"]:
                    _failed(config, w["has"][0], where, f"the process that ran this test ended with code {w['p'].returncode}:\n{w['words'][-3000:]}")
                    left.discard(w["has"][0])
                    todo[:0] = w["has"][1:]
                    w["has"] = []
                    for j, x in enumerate(workers):  # for one that has nothing to do any more its input is closed: those are caught below
                        if x["p"].poll() is None and not x["orders"].closed:
                            give(j)
            elif "done" in what:
                w["has"].remove(what["done"])
                left.discard(what["done"])
                give(k)
            else:
                report = config.hook.pytest_report_from_serializable(config=config, data=what)
                if isinstance(report.longrepr, list):  # where and why a test was skipped: pytest -rs wants it as the tuple it was
                    report.longrepr = tuple(report.longrepr)
                config.hook.pytest_runtest_logreport(report=report)
            if session.shouldfail or session.shouldstop:  # -x, --maxfail
                raise session.Failed(session.shouldfail or session.shouldstop)
        for i in sorted(left):
            _failed(config, i, where, "this test was never run")
    finally:
        for w in workers:
            if w["p"].poll() is None:
                w["p"].terminate()
    return True


def _listen(k: int, r: int, said: queue.Queue) -> None:
    with os.fdopen(r) as f:
        for line in f:
            said.put((k, json.loads(line)))
    said.put((k, None))


def _tell(w: dict, nodeid: str) -> None:
    with _broken():
        print(nodeid, file=w["orders"], flush=True)


class _broken:
    """Writing to a process that has just died: its end is reported on the other line."""

    def __enter__(self): ...

    def __exit__(self, kind, *_):
        return kind is not None and issubclass(kind, (BrokenPipeError, ValueError))


def _failed(config, nodeid: str, where: dict, why: str) -> None:
    config.hook.pytest_runtest_logreport(report=pytest.TestReport(nodeid, where[nodeid], {}, "failed", why, "call"))
