"""The edits of a file, item by item: nothing lost, nothing made up, and the quick reading equals the full one."""

from __future__ import annotations

import random
import re
from collections import Counter

import pytest

from emc_advisor import sexpr as sx
from emc_advisor.items import Edit, Reader, apply_fields, edits, fields, lines

from .test_compare import BOARD

PRO = b'{"net_settings": {"classes": [{"name": "Default", "clearance": 0.2}], "netclass_patterns": [{"pattern": "/CLK*", "netclass": "Fast"}]}, "board": {"design_settings": {"rules": {"min_clearance": 0.1}}}}'


def applied(old, es) -> Counter:
    """The old items with the listed edits made to them."""
    out = old.multiset()
    for e in es:
        if e.op in "-~":
            assert out[e.old] > 0
            out[e.old] -= 1
        if e.op == "~":
            out[apply_fields(e.old, e.fields)] += 1
        elif e.op == "+":
            out[e.new] += 1
    return +out


def check(a: str, b: str, r: Reader | None = None):
    r = r or Reader()
    old, new = r.read(a.encode()), r.read(b.encode())
    assert new.root == sx.parse(b) and old.root == sx.parse(a)
    es, filled = edits(old, new)
    assert applied(old, es) == new.multiset()
    assert sum(n for _, n in lines(es)) == len(es) == sum(n for _, n in lines(es, True))
    return es, filled


def scrambled(text: str, rng: random.Random, n: int) -> str:
    """``n`` random edits of the text: fields, whole items, layers, order, ids."""
    head, *xs = text.rstrip()[:-1].split("\n  (")
    fixed = ("net ", "layers", "general", "version")
    for _ in range(n):
        i, how = rng.randrange(len(xs)), rng.randrange(6)
        if how == 0 and not xs[i].startswith(fixed):
            nums = list(re.finditer(r"(?<=[ (])-?\d+(?:\.\d+)?(?=[ )])", xs[i]))
            if nums:
                m = rng.choice(nums)
                xs[i] = xs[i][: m.start()] + f"{rng.uniform(0, 40):.6f}" + xs[i][m.end():]
        elif how == 1 and not xs[i].startswith(fixed):
            del xs[i]
        elif how == 2 and not xs[i].startswith(fixed):
            xs.insert(rng.randrange(len(xs)), xs[i])
        elif how == 3:
            xs[i] = re.sub(r'\(uuid "[^"]*"\)', lambda _: f'(uuid "u{rng.random()}")', xs[i])
        elif how == 4 and not xs[i].startswith(fixed):
            xs[i] = xs[i].replace('"F.Cu"', '"B.Cu"', 1)
        elif how == 5:
            j = rng.randrange(len(xs))
            xs[i], xs[j] = xs[j], xs[i]
    return head + "".join("\n  (" + x for x in xs) + ")\n"


def test_random_edits_are_told_without_loss_and_read_as_a_fresh_read():
    rng, r = random.Random(1), Reader()
    text = BOARD
    for i in range(150):
        new = scrambled(text, rng, rng.randrange(1, 8))
        check(text, new, r)
        text = new if i % 10 else BOARD


def test_what_kicad_rewrites_is_no_edit():
    head, *xs = BOARD.rstrip()[:-1].split("\n  (")
    xs = [re.sub(r'\(uuid "[^"]*"\)', '(uuid "other")', x) for x in xs]
    xs = [re.sub(r"(?<=[ (])(\d+\.\d+)(?=[ )])", r"\g<1>000", x) for x in xs]
    assert check(BOARD, head + "".join("\n  (" + x for x in reversed(xs)) + ")")[0] == []


def test_new_net_numbers_are_no_edit():
    assert check(BOARD, BOARD.replace("(net 1", "(net @").replace("(net 2", "(net 1").replace("(net @", "(net 2"))[0] == []


def test_a_refill_is_counted_and_never_listed():
    es, filled = check(BOARD, BOARD.replace("(xy 19 0.5)", "(xy 18 0.5)"))
    assert es == [] and filled >= 1


@pytest.mark.parametrize("cut", [1, 3, 700])
def test_a_file_cut_short_is_refused(cut):
    with pytest.raises(ValueError):
        Reader().read(BOARD.rstrip()[:-cut].encode())


def test_strings_that_look_like_items_are_read_as_strings():
    evil = BOARD.replace("(gr_rect", '(gr_text "a\n  (segment (start 0 0)" (at 1 1) (layer "F.SilkS"))\n  (gr_rect', 1)
    r = Reader()
    r.read(BOARD.encode())
    assert evil != BOARD and r.read(evil.encode()).root == sx.parse(evil)


def test_net_classes_and_rules_of_the_project_are_items():
    r = Reader()
    a, b = r.read(BOARD.encode(), PRO), r.read(BOARD.encode(), PRO.replace(b"0.2", b"0.25").replace(b"/CLK*", b"/C*"))
    es, _ = edits(a, b)
    text = [t for t, _ in lines(es)]
    assert applied(a, es) == b.multiset() and '~ netclass "Default": clearance 0.2 -> 0.25' in text and any(t.startswith('+ (netclass_pattern "/C*"') for t in text)


def test_ids_are_counted_and_never_printed():
    ids = [f"{i:08x}-0000-4000-8000-000000000000" for i in range(80)]

    def group(n):
        return ("group", ("mine",), (("members", tuple(ids[:n]), ()),))

    for long in (False, True):
        for e in (Edit("+", "group", None, group(80)), Edit("~", "group", group(3), group(80), fields(group(3), group(80)))):
            text = lines([e], long)[0][0]
            assert "0000-4000" not in text and len(text) < 200
    assert "80_items" in lines([Edit("+", "group", None, group(80))], True)[0][0]
