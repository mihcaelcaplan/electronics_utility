"""Real-KiCad check of the public boards in boards.tsv, as many steps side by side as the computer has room for (or -j N).

    python cloud/check_boards.py OUT PART [-j N] [--rejections] [slug ...]      PART: 1, 2, 3 or all

For each board, in a copy of its own: fetch it with its project and rules files, open it in the running advisor, wait until
KiCad has checked every fix offered, accept all that passed, write them to the board, let kicad-cli check the board as it
was and as it is now, and roll back. One JSON file per board in OUT, and one line on the screen. A board that fails or runs
out of time is reported as such, never as passed. What is done already is skipped, so it can be started again.
The exit code is 1 if a board failed, also one from an earlier start.
With --rejections each board's file also lists the rounds of the advisor's own check and what KiCad rejected in each, and the kinds are
ranked over all boards at the end (and at any time by cloud/rank_rejections.py OUT). It changes no result.

The steps of a board overlap with each other and with those of other boards: KiCad checks the board as it was while the advisor
reads it, and the advisor goes on to the next board while KiCad checks what was written. Each step that keeps a core busy takes
one of N seats. A board that is nearly done goes first, so that few are open at a time."""
import collections, concurrent.futures, concurrent.futures.process, contextlib, csv, hashlib, itertools, json, multiprocessing, os, pathlib, re, shutil, signal, socket, subprocess, sys, tempfile, threading, time, traceback, urllib.error, urllib.request

from emc_advisor import kicad_run

HERE = pathlib.Path(__file__).resolve().parent
REJECTIONS = False  # --rejections
LIMIT = 25 * 60  # seconds for the advisor's own check of one board
GB_A_SEAT = 3  # own choice: an advisor or a KiCad with a large board; a creepage rule takes 7, so of those only one runs at a time


class Seats:
    """N of them. The next free one goes to whoever is nearest to the end of a board: ``turn()`` says how near, 0 is nearest."""

    def __init__(self, n):
        self.free, self.cond, self.waiting, self.count = n, threading.Condition(), {}, itertools.count()

    @contextlib.contextmanager
    def one(self, turn, took, name):
        me = next(self.count)
        with self.cond:
            self.waiting[me] = turn
            self.cond.wait_for(lambda: self.free and min(self.waiting, key=lambda k: (self.waiting[k](), k)) == me)
            del self.waiting[me]
            self.free -= 1
            self.cond.notify_all()
        t = time.time()
        try:
            yield
        finally:
            took[name] = round(time.time() - t, 1)
            with self.cond:
                self.free += 1
                self.cond.notify_all()

    def look_again(self):
        """Someone's turn has changed."""
        with self.cond:
            self.cond.notify_all()


def room():
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else max(1, (os.cpu_count() or 2) // 2)
    return max(1, min(cores, int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30 / GB_A_SEAT)))


def fetch(url, path):
    for n in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "board-check"}), timeout=60) as r:
                path.write_bytes(r.read())
                return True
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
            err = e
        except OSError as e:
            err = e
        time.sleep(2 ** n)
    raise RuntimeError(f"could not fetch {url}: {err}")


def kicad(pcb, out):
    p = kicad_run.run(["kicad-cli", "pcb", "drc", "--format", "json", "--units", "mm", "--severity-all", "--all-track-errors", "-o", str(out), str(pcb)], 1200)
    if p.returncode or not out.exists():
        raise RuntimeError(f"kicad-cli failed on {pcb.name}: {(p.stderr or p.stdout)[-300:]}")
    d = json.loads(out.read_text())
    c = collections.Counter(f"{v['severity']}:{v['type']}" for v in d["violations"])
    c["error:unconnected"] = len(d["unconnected_items"])
    return c, d


def cap(kind):  # KiCad stops listing a kind of violation at about this many
    return 499 if kind.endswith(":clearance") else 199


def open_net(v):
    """The net of an open connection, from "Pad 1 [GND] of C3 on F.Cu". Which two ends KiCad names differs from run to run."""
    nets = {m[1] for i in v["items"] if (m := re.search(r"\[([^\]]*)\]", i.get("description", "")))}
    return nets.pop() if len(nets) == 1 else None


def places(d):
    """Each error by kind and the items it names, so that one gone and one new do not cancel out. Open connections go by their net."""
    got = collections.defaultdict(list)
    for v in d["violations"]:
        if v["severity"] == "error":
            got[v["type"], tuple(sorted(i.get("uuid", "") for i in v["items"]))].append(v)
    for v in d["unconnected_items"]:
        if v["severity"] == "error":
            got[v["type"], ("net", n) if (n := open_net(v)) is not None else tuple(sorted(i.get("uuid", "") for i in v["items"]))].append(v)
    return got


def torn(before, after):
    """[(net, one end, another end)]: pads and vias of the board ``before`` that hung together and no longer do in ``after`` (two files).
    Geometry alone, over all layers: KiCad's count of open connections stays the same when one gap closes and another opens. It sees
    breaks, not narrow necks, and a via that was moved on purpose shows up too."""
    import shapely
    from emc_advisor.board import load_board, via_layers

    def groups(path):  # net -> [{(what, x, y, layers)}]: what hangs together
        b, nets = load_board(path), collections.defaultdict(list)
        cu = set(b.copper_layers)
        for z in b.zones:
            for layer, polys in z.fills.items():
                nets[z.net] += [({layer}, g, None) for g in polys if g is not None and not g.is_empty]
        for t in b.tracks:
            nets[t.net].append(({t.layer}, t.line.buffer(t.width / 2), None))
        for v in b.vias:
            nets[v.net].append((set(via_layers(b, v)) & cu, shapely.Point(v.at).buffer(v.size / 2), ("via", *v.at)))
        for p in b.pads:
            nets[p.net].append((set(p.layers) & cu, p.poly, ("pad", *p.center)))
        out = {}
        for net, items in nets.items():
            home = list(range(len(items)))

            def find(i):
                while home[i] != i:
                    home[i] = i = home[home[i]]
                return i

            shapes = [g for _, g, _ in items]
            for i, j in shapely.STRtree(shapes).query(shapes, predicate="intersects").T.tolist() if net else ():
                if i < j and items[i][0] & items[j][0]:
                    home[find(i)] = find(j)
            got = collections.defaultdict(set)
            for i, (on, _, name) in enumerate(items):
                if name and on and net:
                    got[find(i)].add((name[0], round(name[1], 3), round(name[2], 3), *sorted(on)))
            out[net] = list(got.values())
        return out

    old, new, found = groups(before), groups(after), []
    for net, sets in old.items():
        home = {end: k for k, s in enumerate(new.get(net, [])) for end in s}
        for s in sets:
            parts = {home.get(end, end): end for end in sorted(s)}  # an end that is gone counts as torn off
            first, *rest = parts.values()
            found += [(net, first, end) for end in rest]
    return found


def advise(pcb, work, r, t0):
    """The advisor checks the board, accepts what passed, writes it and rolls it back. True if there is something written to compare, in
    ``work/after``; else ``r`` says why not."""
    before, server = pcb.read_bytes(), None
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        log = open(work / "server.log", "w")
        env = {**os.environ, "EMC_ADVISOR_REJECTIONS": str(work / "rejections.jsonl")} if REJECTIONS else None
        server = subprocess.Popen([sys.executable, "-m", "emc_advisor", "serve", str(pcb), "--port", str(port)], stdout=log, stderr=log, cwd=work, start_new_session=True, env=env)

        def call(path, body=None, timeout=1800):
            q = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            try:
                return json.loads(urllib.request.urlopen(q, timeout=timeout).read())
            except urllib.error.HTTPError as e:
                raise RuntimeError(f"{path}: {e.code} {e.read().decode()[:400]}")

        st, end, calm = {}, time.time() + LIMIT, 0
        while calm < 3:  # done, and still done two looks later
            if time.time() > end:
                raise RuntimeError(f"the advisor's check did not end in {LIMIT // 60} minutes: {st.get('check')}")
            if server.poll() is not None:
                raise RuntimeError("the server ended: " + (work / "server.log").read_text()[-600:])
            time.sleep(1)
            try:
                st = call("/api/status", timeout=30)
            except OSError:
                continue
            if st.get("refused"):
                r["state"], r["why"] = "not checked", "refused: " + st["refused"]["reason"]
                return False
            calm = calm + 1 if st.get("open") and st["check"]["state"] != "running" and not st["writing"] else 0
        r["check"], r["check_s"] = st["check"], round(time.time() - t0, 1)
        a = call("/api/analysis")
        fixes = [f for f in a["findings"] if f.get("preview")]
        r["errors"] = a.get("errors")
        r["findings"], r["main"] = len(a["findings"]), sum(f.get("list") == "main" for f in a["findings"])
        r["fixes"] = dict(collections.Counter(f["preview"]["drc"] for f in fixes))
        r["not_passed"] = [{"title": f["title"], "drc": f["preview"]["drc"], "why": str((f["preview"].get("rules") or {}).get("reason", ""))[:300]} for f in fixes if f["preview"]["drc"] != "passed"]
        good = [f for f in fixes if f["preview"]["drc"] == "passed"]
        r["left_out"] = [{"title": f["title"], "n": n, "says": f["preview"]["summary"][-400:]} for f in fixes
                         if (n := sum(str(u.get("reason", "")).startswith("left out: KiCad rejected") for u in f["preview"].get("unplaced", [])))]
        if st["check"]["state"] not in ("done", "error"):
            r["state"], r["why"] = "not checked", st["check"]["message"]
            return False
        if r["not_passed"] and not good:
            r["state"], r["why"] = "not checked", r["not_passed"][0]["why"]
            return False
        if not good:
            r["state"] = "nothing to write"
            return False
        for f in good:
            call("/api/decide", {"id": f["id"], "action": "accept"})
        rec = call("/api/batch/apply", {"target": "board"})["record"]
        r["written"], r["held_back"] = rec["counts"], [h["reason"][:200] for h in rec["held_back"]]
        after = work / "after"
        shutil.copytree(pcb.parent, after)
        call("/api/batch/rollback", {"batch_id": rec["id"]})
        r["undo_exact"] = pcb.read_bytes() == before
        return True
    finally:
        if REJECTIONS and (work / "rejections.jsonl").exists():
            r["rounds"] = [json.loads(x) for x in (work / "rejections.jsonl").read_text().splitlines()]
        if server and server.poll() is None:
            os.killpg(server.pid, signal.SIGTERM)
            try:
                server.wait(20)
            except subprocess.TimeoutExpired:
                os.killpg(server.pid, signal.SIGKILL)


def apart(fn, *args):
    """``fn(*args)`` in a process of its own, for two reasons: in this one it would hold up all the other boards, and if it is killed, for
    lack of memory say, that costs no other board anything. Once more then; a second death is an error. (result, how often it died)"""
    for died in range(2):
        with concurrent.futures.ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as one:
            try:
                return one.submit(fn, *args).result(), died
            except concurrent.futures.process.BrokenProcessPool:
                pass
    raise RuntimeError(f"the process for {fn.__name__} was killed twice, perhaps for lack of memory")


def check(row, out, seats, kicads):
    """``kicads``: threads for the KiCad runs."""
    t0, r = time.time(), {"slug": row["slug"], "state": "failed", "why": "", "steps_s": {}}
    work = pathlib.Path(tempfile.mkdtemp(prefix=f"b-{row['slug']}-"))
    took, first, early, near = r["steps_s"], None, kicad_run.Run(), [2]
    try:
        board = work / "board"
        board.mkdir()
        pcb = board / urllib.request.unquote(row["url"].split("?")[0].rsplit("/", 1)[1])
        if not fetch(row["url"], pcb):
            raise RuntimeError("the board is no longer at its address")
        if hashlib.sha256(pcb.read_bytes()).hexdigest() != row["sha256"]:
            raise RuntimeError("the file is not the one we know (sha256 differs)")
        r["project_files"] = [e for e in (".kicad_pro", ".kicad_dru") if fetch(row["url"].split("?")[0][:-10] + e, pcb.with_suffix(e))]
        slow = any("creepage" in f.read_text(errors="replace") for f in board.glob("*.kicad_dru"))  # such a run can take 7 GB: one at a time, also with the advisor's

        def run(job, turn, name, of, to):  # the seat before the creepage lock: who holds the lock never waits for a seat
            with seats.one(turn, took, name), job, kicad_run.one_at_a_time("creepage") if slow else contextlib.nullcontext():
                job.check()
                return kicad(of, to)

        asit = work / "as-it-was"  # a copy: the advisor writes to the board and takes it back meanwhile
        shutil.copytree(board, asit)
        with seats.one(lambda: 1, took, "advisor"):
            first = kicads.submit(run, early, lambda: near[0], "kicad_before", asit / pcb.name, work / "a0.json")
            t0 = time.time()
            if not advise(pcb, work, r, t0):
                return r
        near[0] = 0
        seats.look_again()
        after = work / "after"
        keep = out / "keep" / row["slug"]
        shutil.rmtree(keep, ignore_errors=True)
        shutil.copytree(asit, keep / "before")
        shutil.copytree(after, keep / "after")
        second = kicads.submit(run, kicad_run.Run(), lambda: 0, "kicad_after", after / pcb.name, work / "a1.json")
        try:
            with seats.one(lambda: 0, took, "torn"):
                r["torn"], r["torn_died"] = apart(torn, asit / pcb.name, after / pcb.name)
        finally:
            concurrent.futures.wait([second])
        (a0, d0), (a1, d1) = first.result(), second.result()
        p0, p1 = places(d0), places(d1)
        r["new_errors"] = [v for k, vs in p1.items() for v in vs[len(p0.get(k, [])):]]
        r["at_limit"] = {k: [a0[k], a1[k]] for k in sorted(a0 | a1) if max(a0[k], a1[k]) >= cap(k)}
        blind = [k for k in r["at_limit"] if k.startswith("error:")]
        r["kicad"] = {k: [a0[k], a1[k]] for k in sorted(a0 | a1) if a0[k] != a1[k]}
        more = [k for k, (x, y) in r["kicad"].items() if k.startswith("error:") and y > x]
        r["state"] = "passed" if not more and not r["torn"] and not r["new_errors"] and not blind and r["undo_exact"] else "look at this"
        if r["state"] == "passed" and r["not_passed"]:
            r["state"] = "partly checked"
        r["why"] = ", ".join(more) + f"; {len(r['torn'])} torn off" * bool(r["torn"]) + f"; {len(r['new_errors'])} new by place" * bool(r["new_errors"]) + (f"; list may be cut off: {', '.join(blind)}" if blind else "") + ("" if r["undo_exact"] else " undo is not exact")
        return r
    except Exception as e:
        r["why"] = f"{type(e).__name__}: {e}"
        r["trace"] = traceback.format_exc()[-1500:]
        return r
    finally:
        if first:  # no KiCad goes on for a board that is over
            early.stop("the board is over")
            near[0] = 0
            seats.look_again()
            concurrent.futures.wait([first])
        r["seconds"] = round(time.time() - t0, 1)
        (out / f"{row['slug']}.json").write_text(json.dumps(r, indent=1))
        if r["state"] != "failed":
            shutil.rmtree(work, ignore_errors=True)
        print(f"{r['state']:17} {row['slug']:34} {r['seconds']:6.0f} s  fixes {r.get('fixes')}  written {r.get('written')}  {r['why'][:200]}", flush=True)


if __name__ == "__main__":
    args, jobs = sys.argv[1:], room()
    if "--rejections" in args:
        args.remove("--rejections")
        REJECTIONS = True
    if "-j" in args:
        i = args.index("-j")
        jobs = int(args[i + 1])
        del args[i:i + 2]
    out = pathlib.Path(args[0]).resolve()
    out.mkdir(parents=True, exist_ok=True)
    rows = [x for x in csv.DictReader(open(HERE / "boards.tsv"), delimiter="\t") if args[1] in ("all", x["part"]) and (not args[2:] or x["slug"] in args[2:])]
    todo = [x for x in rows if not (out / f"{x['slug']}.json").exists()]
    seats = Seats(jobs)
    # one board more than seats: its files are there when a seat is free
    with concurrent.futures.ThreadPoolExecutor(jobs + 1) as pool, concurrent.futures.ThreadPoolExecutor(2 * jobs + 2) as kicads:
        list(pool.map(lambda x: check(x, out, seats, kicads), todo))
    done = [json.loads((out / f"{x['slug']}.json").read_text()) for x in rows]
    print(len(done), "boards:", dict(collections.Counter(d["state"] for d in done)))
    if REJECTIONS:
        subprocess.run([sys.executable, str(HERE / "rank_rejections.py"), str(out)])
    sys.exit(any(d["state"] == "failed" for d in done))
