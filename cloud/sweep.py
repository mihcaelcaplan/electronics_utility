"""Try other limits on many boards: what would each setting change in the findings?

    python cloud/sweep.py BOARDS... --set checks.RETURN_VIA_MM=2.5 --set "checks.SW_AREA_WARN_MM2=40 slots.SLOT_MIN_MM=15"

BOARDS are .kicad_pcb files, folders, or text files with one path per line. Each ``--set`` is one setting: one limit or several, given as
module.NAME=value. ``--file`` reads settings, one per line. The answer goes to the screen as it comes, and with ``--json`` to a file.

No setting is written anywhere. For each one the advisor is loaded afresh with that number changed in its source, in memory: so it also
reaches names that other modules import, and values worked out from it. The board stays, and with it the shapes ``coppers.kept`` remembers
and the findings of each check, except what a changed limit may have gone into (see ``Copper`` and ``Checks``). A setting skips a board only if no function that ran for it names the limit.
``--check`` works everything out a second time with nothing taken over, and says where the two differ.

KiCad is not run and no fixes are planned: this shows what the checks would say, not that a board is right.
"""

from __future__ import annotations

import argparse
import ast
import builtins
import contextlib
import dis
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import json
import multiprocessing
import os
import pickle
import sys
import time
import types
import warnings
import zlib
from functools import lru_cache
from multiprocessing.connection import wait
from pathlib import Path

HOME = Path(__file__).resolve().parent.parent
PACKAGE = "emc_advisor"
READERS = ("sexpr", "board")  # what makes a board of a file: a kept board is only good for the same text of these
STAY = (*READERS, "coppers")  # loaded once, so that a board and its copper serve every setting. They import nothing else of ours
HOLD = 2  # own choice: so many boards stay in the memory of each process
Setting = tuple[tuple[str, str, object], ...]  # ((module, name, value), ...); () is the present state


# ---- settings ------------------------------------------------------------------------------------


def _spot(tree: ast.Module, name: str) -> tuple:
    """(the node that holds the value, its index in there) of the one place where a module sets ``name``."""
    found = []
    for s in tree.body:
        if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name) and s.target.id == name and s.value:
            found.append((s, None))
        for t in s.targets if isinstance(s, ast.Assign) else ():
            if isinstance(t, ast.Name) and t.id == name:
                found.append((s, None))
            elif isinstance(t, ast.Tuple) and isinstance(s.value, ast.Tuple) and len(t.elts) == len(s.value.elts):
                found += [(s.value, i) for i, e in enumerate(t.elts) if isinstance(e, ast.Name) and e.id == name]
    every = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store)]
    if len(found) != 1 or len(every) != 1 or any(isinstance(n, ast.Global) and name in n.names for n in ast.walk(tree)):
        raise ValueError(f"{name} is not set in exactly one place there")
    return found[0]


def _plain(node):
    """The value of a literal, or of a sum of numbers such as 2 / 3."""
    if all(isinstance(n, (ast.BinOp, ast.UnaryOp, ast.Constant, ast.operator, ast.unaryop)) for n in ast.walk(node)):
        return eval(compile(ast.Expression(node), "", "eval"), {"__builtins__": {}})
    return ast.literal_eval(node)


def read_setting(text: str) -> Setting:
    out = []
    for word in text.split():
        where, eq, value = word.partition("=")
        module, dot, name = where.partition(".")
        file = HOME / PACKAGE / f"{module}.py"
        if not eq or not dot or not file.exists():
            raise ValueError(f"{word}: write it as module.NAME=value")
        node, i = _spot(ast.parse(file.read_text()), name)
        try:
            new, old = ast.literal_eval(value), _plain(node.value if i is None else node.elts[i])
        except (ValueError, SyntaxError):
            raise ValueError(f"{word}: only plain values can be changed, and only to plain values")
        number = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)  # noqa: E731
        if not (number(new) and number(old) or type(new) is type(old)):
            raise ValueError(f"{word}: it is {old!r} now, so it cannot become {new!r}")
        out.append((module, name, new))
    if len({x[:2] for x in out}) < len(out):
        raise ValueError(f"{text}: one limit is given twice")
    return tuple(out)


def _on_import(node):
    """Everything in a module that is worked out while it is loaded: not what a function does when it is called, but its defaults and decorators."""
    for n in ast.iter_child_nodes(node):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and (n is node.body or isinstance(node.body, list) and n in node.body):
            continue
        yield n
        yield from _on_import(n)


@lru_cache(maxsize=1)
def _import_reads() -> frozenset[str]:
    """Every name that is read while the modules are loaded, and every one that goes by another name somewhere."""
    out = set()
    for f in (HOME / PACKAGE).glob("*.py"):
        tree = ast.parse(f.read_text())
        out |= {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names if a.asname}
        for n in _on_import(tree):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                out.add(n.id)
            elif isinstance(n, ast.Attribute):
                out.add(n.attr)
    return frozenset(out)


def used_on_import(setting: Setting) -> bool:
    """Is one of the limits read while the modules are loaded (another value worked out from it, a default, a table), or does it go by another name somewhere?"""
    return any(n in _import_reads() for _, n, _ in setting)


# ---- the advisor with a setting -------------------------------------------------------------------


class _Changed(importlib.abc.MetaPathFinder, importlib.abc.SourceLoader):
    """Loads the modules of the advisor, those a setting names with the new values in place of the old. Each source is compiled once."""

    compiled: dict[str, types.CodeType] = {}

    def __init__(self, setting: Setting) -> None:
        self.new: dict[str, dict] = {}
        for module, name, value in setting:
            self.new.setdefault(f"{PACKAGE}.{module}", {})[name] = value

    def find_spec(self, name, path=None, target=None):
        return importlib.machinery.ModuleSpec(name, self, origin=self.get_filename(name)) if name.rpartition(".")[0] == PACKAGE and Path(self.get_filename(name)).exists() else None

    def get_filename(self, name) -> str:
        return str(HOME / PACKAGE / f"{name.rpartition('.')[2]}.py")

    def get_data(self, path) -> bytes:
        return Path(path).read_bytes()

    def get_code(self, name):
        if name not in self.new:
            if name not in self.compiled:
                self.compiled[name] = compile(self.get_data(self.get_filename(name)), self.get_filename(name), "exec")
            return self.compiled[name]
        tree = ast.parse(self.get_data(self.get_filename(name)))
        for n, value in self.new[name].items():
            node, i = _spot(tree, n)
            new = ast.copy_location(ast.parse(repr(value), mode="eval").body, node)
            if i is None:
                node.value = new
            else:
                node.elts[i] = new
        return compile(ast.fix_missing_locations(tree), self.get_filename(name), "exec")

    def exec_module(self, module) -> None:
        module.__file__ = self.get_filename(module.__name__)
        exec(self.get_code(module.__name__), module.__dict__)


_loaded: dict[Setting, dict] = {}  # in each process: the modules of each setting


def _ours() -> list[str]:
    return [n for n in sys.modules if n == PACKAGE or n.startswith(PACKAGE + ".")]


def reads_anew(setting: Setting) -> bool:
    """Does it change how a file is read? Then nothing at all is taken over."""
    return any(m in STAY for m, _, _ in setting)


def advisor(setting: Setting):
    """``emc_advisor.analysis`` with this setting, as if its source said so. It is the one that counts until the next call: functions
    that import something when they run get it from here too."""
    base = {} if setting == () or reads_anew(setting) else {n: m for n, m in _loaded[()].items() if n.rpartition(".")[2] in STAY}
    for n in _ours():
        del sys.modules[n]
    if setting in _loaded:
        sys.modules.update(_loaded[setting])
    else:
        finder = _Changed(setting)
        sys.meta_path.insert(0, finder)
        try:
            sys.modules.update(base)
            for module in ("analysis", *(m for m, _, _ in setting)):
                importlib.import_module(f"{PACKAGE}.{module}")
        finally:
            sys.meta_path.remove(finder)
        for module, name, value in setting:
            if (now := getattr(sys.modules[f"{PACKAGE}.{module}"], name)) != value:
                raise RuntimeError(f"{module}.{name} is {now!r} and not {value!r}")
        sys.modules[f"{PACKAGE}.analysis"].newer_than_cli = lambda version: None  # it would ask KiCad for its version
        if len(_loaded) > 40:
            del _loaded[next(s for s in _loaded if s)]
    _loaded[setting] = {n: sys.modules[n] for n in _ours()}  # with what was imported since
    return sys.modules[f"{PACKAGE}.analysis"]


def _import_all() -> None:
    """Also what functions import only when they run: ``Copper`` has to know all code that may be called."""
    done: set[str] = set()
    while new := {n for n in _ours() if n != PACKAGE} - done:
        done |= new
        for n in new:
            for i in ast.walk(ast.parse(Path(sys.modules[n].__file__).read_text())):
                if isinstance(i, ast.ImportFrom) and i.level == 1:
                    for m in [i.module] if i.module else [a.name for a in i.names]:
                        importlib.import_module(f"{PACKAGE}.{m}")
    _loaded[()] = {n: sys.modules[n] for n in _ours()}


# ---- what a board keeps from one setting to the next ------------------------------------------------


def _codes(code):
    yield code
    for c in code.co_consts:
        if isinstance(c, types.CodeType):
            yield from _codes(c)


def _names(code) -> set[str]:
    """Every name this code mentions, with the functions inside it; texts too where it asks for attributes by text."""
    out = {n for c in _codes(code) for n in c.co_names}
    return out | {s for c in _codes(code) for s in c.co_consts if isinstance(s, str)} if "getattr" in out else out


def _parts(x) -> tuple[set, set]:
    """(the code, the classes of ours) that come with a value: a function, also behind a decorator, a class, an instance, or a table of these."""
    codes, classes, todo, seen = set(), set(), [x], set()
    while todo:
        x = todo.pop()
        if id(x) in seen:
            continue
        seen.add(id(x))
        if isinstance(x, types.FunctionType):
            codes.add(x.__code__)
            todo += _given(x)
        elif isinstance(x, (staticmethod, classmethod, types.MethodType)):
            todo.append(x.__func__)
        elif isinstance(x, property):
            todo += [x.fget, x.fset]
        elif isinstance(x, dict):
            todo += [*x, *x.values()]
        elif isinstance(x, (list, tuple, set, frozenset)):
            todo += x
        kind = x if isinstance(x, type) else type(x)
        if kind.__module__.startswith(PACKAGE + "."):
            classes.add(kind)
        if not isinstance(x, type):
            todo += [f for n in ("__wrapped__", "func") if callable(f := getattr(x, n, None))]
    return codes, classes


def _where(code) -> tuple:
    return Path(code.co_filename).name, code.co_firstlineno, code.co_qualname, zlib.crc32(code.co_code)


class Code:
    """What a function may reach, told from the code without running it. Every function it names, and every method of a name it asks for, of any class
    that may exist by then: one that the code reached so far names, or that ``at_hand`` holds. So this errs on the side of too much."""

    def __init__(self) -> None:
        self.modules = {m.__file__: m for n, m in _loaded[()].items() if n != PACKAGE}
        self.plain: dict[str, list] = {}  # functions and classes of the modules themselves
        for m in self.modules.values():
            for x in vars(m).values():
                if getattr(x, "__module__", None) == m.__name__ and hasattr(x, "__qualname__"):
                    self.plain.setdefault(x.__name__, []).append(x)
        self.read: dict = {}
        self.here: dict[tuple, types.CodeType] = {}
        self.at_hand = {x for f in STAY for x in vars(sys.modules[f"{PACKAGE}.{f}"]).values() if isinstance(x, type)} | {sys.modules[f"{PACKAGE}.project"].Setup}
        self.at_hand = self.follow(sys.modules[f"{PACKAGE}.analysis"].build_context.__code__)[2]  # what a check is given

    def present(self, code):
        """The same code as it is without a setting."""
        if code.co_filename in self.modules and not self.here:
            for f in self.modules:
                self.here.update({_where(c): c for c in _codes(compile(Path(f).read_text(), f, "exec"))})
        return self.here.get(_where(code), code)

    def _read(self, code) -> tuple:
        """(names, codes, classes, attributes, attributes asked of ``self`` with its class) of one function, with those inside it"""
        if code in self.read:
            return self.read[code]
        names, objects, attrs, own = _names(code), [], set(), set()
        for c in _codes(code):
            of = vars(self.modules[c.co_filename]) if c.co_filename in self.modules else {}
            steps = [i for i in dis.get_instructions(c) if i.opname != "PUSH_NULL"]
            local = any(i.opname == "IMPORT_NAME" for i in steps)
            cls = of.get(c.co_qualname.partition(".")[0])
            for before, i in zip([None, *steps], steps):
                x = i.argval
                if i.opname in ("LOAD_GLOBAL", "LOAD_NAME") and x in of:
                    objects.append(of[x])
                elif i.opname == "IMPORT_FROM" or i.opname in ("LOAD_GLOBAL", "LOAD_NAME") and not hasattr(builtins, x):
                    objects += self.plain.get(x, ())
                elif i.opname in ("LOAD_ATTR", "LOAD_METHOD", "LOAD_SUPER_ATTR"):
                    module = of.get(before.argval) if before.opname == "LOAD_GLOBAL" else None
                    if isinstance(module, types.ModuleType):
                        objects.append(getattr(module, x, None))
                    elif isinstance(cls, type) and before.opname in ("LOAD_FAST", "LOAD_DEREF") and before.argval == "self":
                        own.add((cls, x))
                    else:
                        attrs.add(x)
                    if local:
                        objects += self.plain.get(x, ())
                elif i.opname == "LOAD_CONST" and isinstance(x, str) and "getattr" in names:
                    attrs.add(x)
                    objects += self.plain.get(x, ())
        parts = [_parts(x) for x in objects if not isinstance(x, types.ModuleType)]
        self.read[code] = names, set().union(*(c for c, _ in parts)), set().union(*(k for _, k in parts)), attrs, own
        return self.read[code]

    def follow(self, code) -> tuple[frozenset[str], set, set]:
        """(every name in this code and in all it may call, the code of all that, the classes)"""
        seen, todo, names, attrs, own = set(), {code}, set(), set(), set()
        classes, size = set(self.at_hand), None
        while todo or size != (len(classes), len(attrs), len(own)):
            size = len(classes), len(attrs), len(own)
            while todo:
                seen.add(c := todo.pop())
                n, codes, kinds, a, o = self._read(c)
                names |= n
                classes |= kinds
                attrs |= a
                own |= o
                todo |= codes - seen
            for k in list(classes):
                for b in k.__mro__:
                    if b.__module__.startswith(PACKAGE + "."):
                        for n, f in vars(b).items():
                            if n in attrs or n.startswith("__") or any(n == x and (issubclass(k, s) or issubclass(s, k)) for s, x in own):
                                if n not in ("__dict__", "__weakref__", "__doc__", "__annotations__", "__dataclass_fields__"):
                                    codes, kinds = _parts(f)
                                    todo |= codes - seen
                                    classes |= kinds
        return frozenset(names), {x for c in seen for x in _codes(c)}, classes


class Copper:
    """Decides what ``coppers.kept`` may hand from one setting to another. A shape is taken over only if
    - nothing the function that made it could call names a changed limit (see ``Code``);
    - what the function was given beside the board (numbers, sets, shapes) is equal to what it was given then, whatever the key says. Only a
      ``Context`` cannot be compared: there the rule in coppers.py holds, and ``--check`` tests it."""

    def __init__(self, original, folder: str) -> None:
        self.original, self.now, self.code = original, frozenset(), None
        text = b"".join(f.name.encode() + f.read_bytes() for f in sorted((HOME / PACKAGE).glob("*.py"))) + Path(__file__).read_bytes() + sys.version.encode()
        self.file = Path(folder) / f"{hashlib.sha256(text).hexdigest()}.reach"  # following the code takes seconds, so it is done once for each state of it
        self.reach = pickle.loads(self.file.read_bytes()) if self.file.exists() else {}

    def follow(self, code) -> tuple[frozenset[str], frozenset[tuple]]:
        """(every name in this code and in all it may call, where all that code is)"""
        if (key := _where(code)) not in self.reach:
            if self.code is None:
                now = {n: sys.modules[n] for n in _ours()}
                advisor(())
                _import_all()
                self.code = Code()
                for n in _ours():
                    del sys.modules[n]
                sys.modules.update(now)
            names, codes, _ = self.code.follow(self.code.present(code))
            self.reach[key] = names, frozenset(map(_where, codes))
            part = self.file.with_suffix(f".{os.getpid()}")
            part.write_bytes(pickle.dumps(self.reach))
            part.replace(self.file)
        return self.reach[key]

    def reached(self, code) -> frozenset[str]:
        """Every name in this code and in all it may call."""
        return self.follow(code)[0]

    def functions(self, make) -> list:
        """``make`` and the functions it was given."""
        out, todo = [], [make]
        while todo:
            f = todo.pop()
            if f not in out:
                out.append(f)
                todo += [v for v in _given(f) if isinstance(v, types.FunctionType)]
        return out

    def begin(self, board, setting: Setting, anywhere: bool) -> None:
        """From here on ``setting`` counts for this board: forget what it may change, and what was made under another one that may not hold here."""
        self.now, self.anywhere = frozenset(n for _, n, _ in setting), anywhere
        self.board, self.seen = board, set()
        for x in (board, *board.footprints, *board.tracks, *board.zones, *board.vias, *board.pads):  # notes of the advisor's own on the parts of a board
            for k in [k for k in x.__dict__ if k.startswith("_") and k not in ("_kept", "_line", "_made") and k not in x.__dataclass_fields__]:
                del x.__dict__[k]
        self._drop(board, self.now)

    def end(self, board) -> None:
        self._drop(board, self.now)

    def _drop(self, board, names) -> None:
        if (memo := board.__dict__.get("_kept")) is None:
            return
        made = board.__dict__.setdefault("_made", {})
        for key in list(memo[1]):
            if self.anywhere or key not in made or any(names & self.reached(f.__code__) for f in self.functions(made[key])) or _of_a_setting(memo[1][key]):
                del memo[1][key]
                made.pop(key, None)

    def kept(self, board, key, make):
        if board is not self.board:
            return self.original(board, key, make)
        made, memo = board.__dict__.setdefault("_made", {}), board.__dict__.get("_kept")
        if key not in self.seen:
            self.seen.add(key)
            if memo and key in memo[1] and not (key in made and _same(made[key], make)):
                del memo[1][key]
            if not memo or key not in memo[1]:
                made[key] = make
        return self.original(board, key, make)


def _given(f) -> list:
    cells = []
    for c in f.__closure__ or ():
        try:
            cells.append(c.cell_contents)
        except ValueError:  # not set yet
            cells.append(None)
    return [*cells, *(f.__defaults__ or ()), *(f.__kwdefaults__ or {}).values()]


def _same(a, b) -> bool:
    if a is b:
        return True
    if isinstance(a, types.FunctionType) and isinstance(b, types.FunctionType):
        x, y = _given(a), _given(b)
        return a.__code__ == b.__code__ and len(x) == len(y) and all(map(_same, x, y))
    if type(a).__module__.startswith(PACKAGE + ".") or type(b).__module__.startswith(PACKAGE + "."):
        return type(a).__qualname__ == type(b).__qualname__ and getattr(a, "board", 0) is getattr(b, "board", 1)
    try:
        return type(a) is type(b) and (isinstance(a, (set, frozenset)) and a == b or pickle.dumps(a) == pickle.dumps(b))
    except Exception:
        return False


def _of_a_setting(x) -> bool:
    """Does it hold an object of a class that every setting has its own of?"""
    if isinstance(x, dict):
        return any(map(_of_a_setting, x)) or any(map(_of_a_setting, x.values()))
    if isinstance(x, (list, tuple, set, frozenset)):
        return any(map(_of_a_setting, x))
    m = type(x).__module__
    return m.startswith(PACKAGE + ".") and m.rpartition(".")[2] not in STAY


# ---- in the processes -----------------------------------------------------------------------------


class Refused(Exception):
    """The advisor does not take this file."""


def _no_programs(event: str, args) -> None:
    if event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"):
        raise RuntimeError("a sweep starts no other program, KiCad least of all")


def _reader() -> str:
    import numpy
    import shapely

    h = hashlib.sha256(f"{sys.version} {numpy.__version__} {shapely.__version__} {shapely.geos_version}".encode())
    for f in READERS:
        h.update((HOME / PACKAGE / f"{f}.py").read_bytes())
    return h.hexdigest()


def read_board(path: str, folder: str):
    """(the board, the sha256 of its file). Reading it takes seconds, so the result is kept in ``folder``, under a name made of the content of the
    file and of the code that read it. A folder only you can write to: what lies there is trusted."""
    from emc_advisor import board as b

    data = Path(path).read_bytes()
    sha = hashlib.sha256(data)
    kept = Path(folder) / f"{sha.hexdigest()}-{_reader()[:16]}.board"
    if kept.exists():
        b._read[sha.digest()] = kept.read_bytes()  # load_board finds it by the content of the file, as if it had just read it
    new = sha.digest() not in b._read
    try:
        try:
            out = b.load_board(path, data)
        except b.UnsupportedBoardFormat:
            raise
        except Exception:  # what was kept is spoilt, cut short for example: read the file itself
            if new:
                raise
            b._read.pop(sha.digest(), None)
            new, out = True, b.load_board(path, data)
    except b.UnsupportedBoardFormat as e:
        raise Refused(str(e))
    if new:
        part = kept.with_suffix(f".{os.getpid()}")
        part.write_bytes(b._read[sha.digest()])
        part.replace(kept)
    return out, sha.hexdigest()


def _beside(path: str) -> dict:
    """The files of the same project, by their time and size, and by what the short ones say: the user's answers, the net classes, the rules."""
    p = Path(path)
    said = lambda f: zlib.crc32(f.read_bytes()) if f.suffix in (".json", ".kicad_pro", ".kicad_dru") else 0  # noqa: E731
    return {f.name: (f.stat().st_mtime_ns, f.stat().st_size, said(f)) for f in p.parent.iterdir() if f.name.startswith(p.stem) and f.is_file()}


def _rows(result: dict) -> dict[str, dict]:
    """What counts of each finding."""
    return {f["id"]: {"title": f["title"], "check": f["check"], "list": f["list"], "metric": f.get("metric_value"),
                      "all": json.dumps({k: v for k, v in f.items() if k != "place"}, sort_keys=True, default=str)} for f in result["findings"]}


TOOL = 4  # a free number for ``sys.monitoring``


class _Watch:
    """Which functions of the advisor run. Needs Python 3.12; without it ``names`` is None, and every board is worked out for every setting."""

    def __init__(self) -> None:
        self.m, self.codes, self.part = getattr(sys, "monitoring", None), set(), set()

    def __enter__(self):
        if self.m:
            self.m.use_tool_id(TOOL, "sweep")
            self.m.register_callback(TOOL, self.m.events.PY_START, lambda code, _: self.codes.add(code) or self.part.add(code) or self.m.DISABLE)
            self.m.restart_events()
            self.m.set_events(TOOL, self.m.events.PY_START)
        return self

    def __exit__(self, *_) -> None:
        if self.m:
            self.m.set_events(TOOL, 0)
            self.m.free_tool_id(TOOL)

    def begin(self) -> None:
        """From here on ``part`` collects what runs."""
        self.part.clear()
        if self.m:
            self.m.restart_events()

    @staticmethod
    def ours(codes) -> list:
        return [c for c in codes if f"{os.sep}{PACKAGE}{os.sep}" in c.co_filename and c.co_name != "<module>"]

    @property
    def names(self) -> set[str] | None:
        """Every global name these functions mention. What a module does itself is ``used_on_import``'s part."""
        return set().union(*map(_names, self.ours(self.codes))) if self.m else None


LAZY = {"gate_ends", "cable_nets", "known_cable_nets"}  # worked out by whoever asks first


class Checks:
    """The findings of each check for one board, taken over by a setting that cannot have changed them: neither the check, nor how its ``Context`` is
    built, nor anything these may call names a changed limit. What follows the checks (one fault, one place; the order; the lists) is always done anew."""

    def __init__(self, copper: Copper) -> None:
        self.copper, self.kept, self.sure = copper, {}, True

    def surely(self, function, watch: _Watch) -> bool:
        """Did nothing run that ``Code`` did not foresee?"""
        ran = [c for c in watch.ours(watch.part) if not c.co_filename.endswith(f"{os.sep}coppers.py")]  # that one has no limits
        return watch.m is not None and {_where(c) for c in ran} <= self.copper.follow(function.__code__)[1]

    def context(self, build, watch: _Watch):
        """``analysis.build_context``, watched."""
        def ask(*a, **k):
            watch.begin()
            out = build(*a, **k)
            self.sure = self.sure and self.surely(build, watch)
            return out
        return ask

    def run(self, analysis, setting: Setting, share: bool, watch: _Watch):
        """The checks to put in place of ``analysis.ALL_CHECKS``."""
        now = {n for _, n, _ in setting}
        reached = lambda f: now & self.copper.reached(f.__code__)  # noqa: E731
        share = share and not reached(analysis.build_context)
        return [self._one(f, watch) if share and not reached(f) else f for f in analysis.ALL_CHECKS]

    def _one(self, check, watch):
        def ask(ctx):
            if self.sure and name in self.kept:
                found, left_out = pickle.loads(self.kept[name])  # objects of this setting's classes, and of nobody else's
                ctx.not_checked += left_out
                return found
            before, n = {k: _size(v) for k, v in vars(ctx).items()}, len(ctx.not_checked)
            watch.begin()
            found = check(ctx)
            touched = {k for k, v in vars(ctx).items() if not k.startswith("_") and k not in LAZY | {"not_checked"} and (k not in before or _size(v) != before[k])}
            if self.surely(check, watch) and not touched and not any(map(_of_the_board, found)):
                self.kept[name] = pickle.dumps((found, ctx.not_checked[n:]), pickle.HIGHEST_PROTOCOL)
            return found
        name = ask.__name__ = check.__name__
        return ask


def _size(x) -> tuple:
    return id(x), len(x) if hasattr(x, "__len__") else 0


def _of_the_board(x) -> bool:
    """Does it hold a part of the board? A copy of that would not be the same part."""
    if isinstance(x, dict):
        return any(map(_of_the_board, x)) or any(map(_of_the_board, x.values()))
    if isinstance(x, (list, tuple, set, frozenset)):
        return any(map(_of_the_board, x))
    m = type(x).__module__
    if m.startswith(PACKAGE + "."):
        return type(x).__name__ not in ("Finding", "Shape") or any(map(_of_the_board, vars(x).values()))
    return False


class Bench:
    """One process: the advisor, and the boards it holds."""

    def __init__(self, folder: str, check: bool) -> None:
        warnings.filterwarnings("ignore")
        sys.path.insert(0, str(HOME))
        sys.meta_path.insert(0, _Changed(()))
        self.folder, self.check, self.boards, self.anywhere = folder, check, {}, set()
        with _Watch() as w:  # what ran on import counts for every board
            advisor(())
        self.on_import = w.names
        coppers = sys.modules[f"{PACKAGE}.coppers"]
        self.copper = Copper(coppers.kept, folder)
        for m in [sys.modules[n] for n in _ours()]:  # those loaded already; the later ones import it from coppers
            if getattr(m, "kept", None) is self.copper.original:
                m.kept = self.copper.kept
        sys.addaudithook(_no_programs)

    def hold(self, path: str):
        """The board, always the same object while it is held."""
        if path not in self.boards:
            advisor(())
            while len(self.boards) >= HOLD:
                del self.boards[next(iter(self.boards))]
            self.boards[path] = *read_board(path, self.folder), _beside(path), Checks(self.copper)
        else:
            self.boards[path] = self.boards.pop(path)  # the last used at the end
        return self.boards[path]

    @staticmethod
    def _state(path: str) -> tuple:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest(), _beside(path)

    def analyse(self, path: str, setting: Setting, alone: bool = False, watch: _Watch | None = None) -> dict:
        if alone or reads_anew(setting):  # nothing taken over
            advisor(())
            sha = hashlib.sha256(Path(path).read_bytes()).hexdigest()
            analysis = advisor(setting)
            if reads_anew(setting):
                board = None
            else:
                board, sha = read_board(path, self.folder)
        else:
            board, sha, beside, checks = self.hold(path)
            analysis = advisor(setting)
            self.copper.begin(board, setting, setting in self.anywhere)
        all_checks, build = analysis.ALL_CHECKS, analysis.build_context
        try:
            if board is None or alone:
                _, r = analysis.analyse(path, board=board, fixes=False)
            else:
                with watch or _Watch() as w:
                    analysis.ALL_CHECKS = checks.run(analysis, setting, setting not in self.anywhere, w)
                    analysis.build_context = checks.context(build, w)
                    _, r = analysis.analyse(path, board=board, fixes=False)
        except Exception as e:
            raise Refused(str(e)) if type(e).__name__ == "UnsupportedBoardFormat" else e
        finally:
            analysis.ALL_CHECKS, analysis.build_context = all_checks, build
            if board is not None and not alone:
                self.copper.end(board)
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != sha or path in self.boards and self.boards[path][1:3] != (sha, _beside(path)):
            self.boards.pop(path, None)
            raise RuntimeError("the file, or one beside it, was changed while the sweep ran")
        if r["errors"]:
            raise RuntimeError(f"{r['errors'][0]['check']} failed: {r['errors'][0]['error']}")
        return _rows(r)

    def present(self, path: str) -> dict:
        """The findings as they are now, and every name that a function mentions which ran for them."""
        c = time.process_time()
        self.hold(path)
        read = time.process_time() - c
        advisor(())
        for n in _ours():  # what functions remember between calls: those that count for this board have to run again
            for x in list(vars(sys.modules[n]).values()):
                if hasattr(x, "cache_clear"):
                    x.cache_clear()
        w = _Watch()
        rows = self.analyse(path, (), watch=w)
        return {"rows": rows, "state": self._state(path), "names": None if w.names is None else w.names | self.on_import, "read_s": read, "cpu_s": time.process_time() - c}

    def changed(self, path: str, setting: Setting, anywhere: bool, was: dict, state: tuple) -> dict:
        """``was``: the present findings, worked out when the files were in this ``state``, maybe by another process. ``anywhere``: the setting may
        show under other names too, so nothing is taken over but the board."""
        c = time.process_time()
        if anywhere:
            self.anywhere.add(setting)
        now = self.analyse(path, setting)
        if self._state(path) != state:
            self.boards.pop(path, None)
            raise RuntimeError("the file, or one beside it, was changed while the sweep ran")
        out = {"changes": changes(was, now), "order": [i for i in now if i in was] != [i for i in was if i in now], "cpu_s": time.process_time() - c, "sha": digest(now)}
        if self.check and digest(self.analyse(path, setting, alone=True)) != out["sha"]:
            raise RuntimeError("--check: with nothing taken over the findings are different. Do not trust this sweep")
        return out


def digest(rows: dict) -> str:
    """All of every finding, in order."""
    return hashlib.sha256("\n".join(r["all"] for r in rows.values()).encode()).hexdigest()


def changes(was: dict, now: dict) -> list[dict]:
    out = []
    for i in [*was, *(i for i in now if i not in was)]:
        a, b = was.get(i), now.get(i)
        x = b or a
        row = {"id": i, "check": x["check"], "title": x["title"], "list": x["list"]}
        if a is None or b is None:
            out.append({**row, "change": "new" if a is None else "gone"})
            continue
        if a["list"] != b["list"]:
            out.append({**row, "change": f"moved to {b['list']}"})
        if a["metric"] != b["metric"]:
            out.append({**row, "change": "metric", "was": a["metric"], "now": b["metric"]})
        if a["list"] == b["list"] and a["metric"] == b["metric"] and a["all"] != b["all"]:
            out.append({**row, "change": "text"})
    return out


def _work(pipe, folder: str, check: bool) -> None:
    bench = None
    while (job := pipe.recv()) is not None:
        try:
            bench = bench or Bench(folder, check)
            pipe.send(("done", bench.present(job[0]) if job[1] is None else bench.changed(*job)))
        except Refused as e:
            pipe.send(("refused", str(e)))
        except Exception as e:  # as text: a class of the advisor's own is not known on the other side
            pipe.send(("error", f"{type(e).__name__}: {e}"))


# ---- the sweep ------------------------------------------------------------------------------------


class _Hand:
    """A process, and which boards it holds."""

    def __init__(self, ctx, folder, check) -> None:
        self.pipe, far = ctx.Pipe()
        self.process = ctx.Process(target=_work, args=(far, str(folder), check), daemon=True)
        self.process.start()
        far.close()  # so that its end is seen here
        self.job, self.holds = None, []

    def send(self, job) -> None:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):  # it has just died: that shows when its answer is waited for
            self.pipe.send(job)


def sweep(boards: list[Path], settings: list[str], folder: Path, jobs: int, say=print, check: bool = False) -> dict:
    """Largest board first. As soon as one is read its settings run, in the process that holds it, while others are still being read. A process with
    nothing left of its own reads the next board, and when all are read helps with the board that has most left."""
    todo = [(s, read_setting(s)) for s in settings]
    always = {x for _, x in todo if reads_anew(x) or used_on_import(x)}
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    source, same = _source(), True
    t0, size = time.time(), {str(p): p.stat().st_size for p in {b.resolve() for b in boards}}
    out: dict = {"kicad": "not run", "fixes": "not planned", "boards": {}, "settings": {s: {} for s in settings}}
    names = _short(size)
    unread = sorted(size, key=lambda p: (-size[p], p))
    left: dict[str, list[int]] = {}  # the settings each board still waits for
    rows: dict[str, dict] = {}
    states: dict[str, tuple] = {}
    ctx = multiprocessing.get_context("spawn")
    hands = [_Hand(ctx, folder, check) for _ in range(max(1, min(jobs, len(size) * max(1, len(todo)))))]

    def give(h: _Hand) -> None:
        own = [p for p in h.holds if left.get(p)]
        if own:
            p = own[-1]
        elif unread:
            p = unread.pop(0)
            h.job = p, None
            h.send((p, None))
            return
        elif any(left.values()):
            p = max(left, key=lambda p: len(left[p]) * size[p])
        else:
            return
        h.job = p, left[p].pop(0)
        h.send((p, todo[h.job[1]][1], todo[h.job[1]][1] in always, rows[p], states[p]))

    try:
        while True:
            for k, h in enumerate(hands):
                if h.job is None and not h.process.is_alive():  # it died with nothing to do, so nothing is lost
                    hands[k] = h = _Hand(ctx, folder, check)
                if h.job is None:
                    give(h)
            busy = [h for h in hands if h.job is not None]
            if not busy:
                break
            ready = wait([h.pipe for h in busy])
            same = same and _source() == source  # at every answer: it may be put back before the end
            for pipe in ready:
                h = next(h for h in hands if h.pipe is pipe)
                (p, k), h.job = h.job, None
                try:
                    how, r = pipe.recv()
                except (EOFError, OSError):  # it is gone, with the boards it held
                    how, r = "error", f"the process died with exit code {h.process.join(5) or h.process.exitcode}"
                    hands[hands.index(h)] = _Hand(ctx, folder, check)
                h.holds = [*(x for x in h.holds if x != p), p][-HOLD:]
                into, what = (out["boards"], names[p]) if k is None else (out["settings"][todo[k][0]], f"{names[p]}  {todo[k][0]}")
                at = f"{time.time() - t0:6.1f} s  {what}: "
                if how != "done":
                    into[p] = {how: r}
                    say(at + ("refused: " if how == "refused" else "NOT WORKED OUT: ") + r[:200])
                elif k is not None:
                    into[p] = r
                    say(at + _count(r))
                else:
                    rows[p], states[p] = r["rows"], r["state"]
                    into[p] = {x: r[x] for x in ("read_s", "cpu_s")} | {"findings": len(rows[p]), "main": sum(x["list"] == "main" for x in rows[p].values()), "at_s": time.time() - t0, "sha": digest(rows[p])}
                    say(at + f"read, {len(rows[p])} findings now")
                    left[p] = []
                    for n, (text, x) in enumerate(todo):
                        if check or x in always or r["names"] is None or r["names"] & {name for _, name, _ in x}:
                            left[p].append(n)
                        else:
                            out["settings"][text][p] = {"changes": [], "order": False, "cpu_s": 0.0, "sha": into[p]["sha"], "not_asked": True}
    finally:
        for h in hands:
            h.process.terminate() if h.job is not None else h.send(None)
    out["wall_s"], out["source_changed"] = time.time() - t0, not same or _source() != source
    return out


def _source() -> str:
    """What the advisor's source says now. If that changes during a sweep, a difference may come from there and not from the setting."""
    return hashlib.sha256(b"".join(f.name.encode() + f.read_bytes() for f in sorted((HOME / PACKAGE).glob("*.py")))).hexdigest()


def _short(paths) -> dict[str, str]:
    """{path: the name of the file, with its folder if there are two of that name}"""
    all_ = [Path(p).name for p in paths]
    return {p: Path(p).name if all_.count(Path(p).name) == 1 else "/".join(Path(p).parts[-2:]) for p in paths}


def _count(r: dict) -> str:
    n: dict[str, int] = {}
    for c in r["changes"]:
        n[c["change"]] = n.get(c["change"], 0) + 1
    return ", ".join([f"{v} {k}" for k, v in n.items()] + (["another order"] if r["order"] else [])) or "nothing changes"


def report(out: dict) -> list[str]:
    name = _short(out["boards"]).get
    lines, no = [], {p: r["refused"] for p, r in out["boards"].items() if "refused" in r}
    bad = [p for p, r in out["boards"].items() if "error" in r]
    for s, rs in out["settings"].items():
        ok = {p: r for p, r in rs.items() if "changes" in r}
        hit = {p: r for p, r in ok.items() if r["changes"] or r["order"]}
        lines.append(f"\n{s}: {len(hit)} of {len(ok)} boards change" + (f", {len(rs) - len(ok)} NOT WORKED OUT" if len(rs) > len(ok) else ""))
        if ok:
            lines.append("  together: " + _count({"changes": [c for r in ok.values() for c in r["changes"]], "order": False}))
        if n := sum("not_asked" in r for r in ok.values()):
            lines.append(f"  on {n} of the boards nothing that ran names the limit")
        for p, r in hit.items():
            lines.append(f"  {name(p)}: {_count(r)}")
            told = [c for c in r["changes"] if c["change"] != "text"]
            lines += [f"    {c['change']}: {c['title'][:110]}" + (f" ({c['was']} -> {c['now']})" if c["change"] == "metric" else "") for c in told[:12]]
            if len(told) > 12:
                lines.append(f"    and {len(told) - 12} more, all of them in --json")
    lines.append(f"\n{len(out['boards']) - len(bad) - len(no)} boards, {out['wall_s']:.1f} s")
    lines += [f"Refused by the advisor, so in no count: {name(p)}: {why[:120]}" for p, why in no.items()]
    if bad:
        lines.append(f"NOT WORKED OUT, so in no count: {', '.join(map(name, bad))}")
    if out["source_changed"]:
        lines.append("DO NOT TRUST THIS: the source of the advisor was changed while the sweep ran. Start it again.")
    lines.append("KiCad was not run and no fixes were planned: nothing here was checked by KiCad.")
    return lines


def _files(given: list[str]) -> list[Path]:
    out = []
    for g in map(Path, given):
        if g.is_dir():
            out += sorted(g.rglob("*.kicad_pcb"))
        elif g.suffix == ".kicad_pcb":
            out.append(g)
        else:
            out += [Path(x.strip()) for x in g.read_text().splitlines() if x.strip()]
    return out


def main() -> int:
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("boards", nargs="+")
    a.add_argument("--set", action="append", default=[])
    a.add_argument("--file", type=Path)
    a.add_argument("--jobs", type=int, default=os.cpu_count() or 1)
    a.add_argument("--keep", type=Path, default=Path.home() / ".cache" / "emc-advisor-sweep", help="where boards that were read are kept. Use a folder only you can write to")
    a.add_argument("--json", type=Path)
    a.add_argument("--check", action="store_true", help="work everything out twice, the second time with nothing taken over")
    o = a.parse_args()
    settings = o.set + ([x.strip() for x in o.file.read_text().splitlines() if x.strip() and not x.startswith("#")] if o.file else [])
    try:
        out = sweep(_files(o.boards), list(dict.fromkeys(settings)), o.keep, o.jobs, lambda x: print(x, flush=True), o.check)
    except ValueError as e:
        a.error(str(e))
    print("\n".join(report(out)))
    if o.json:
        o.json.write_text(json.dumps(out, indent=1))
    return 1 if out["source_changed"] or any("error" in r for r in [*out["boards"].values(), *(x for rs in out["settings"].values() for x in rs.values())]) else 0


if __name__ == "__main__":
    sys.exit(main())
