"""Merging and ranking move findings, they never drop one: each is found again as its own entry or named inside another.

``EMC_BOARDS`` may name a JSON list of board files to run this on as well."""

from __future__ import annotations

import json
import os

import pytest

from emc_advisor import analysis
from emc_advisor.checks import ALL_CHECKS
from emc_advisor.findings import MAIN_MAX, _about, rank
from emc_advisor.project import Setup
from emc_advisor.slots import refine

from .test_lists import SLOT4, trace
from .test_return_path import C4, FAR, make
from .test_slots import CUTTER, WIDE, down

BOARDS = json.load(open(os.environ["EMC_BOARDS"])) if os.environ.get("EMC_BOARDS") else []


def nothing_lost(ctx, found) -> list:
    """``found``: what the checks returned. Ranks it and returns it, after checking that all of it is still there."""
    before = [f.id for f in found]
    after = rank(refine(ctx, list(found)))
    at = {f.id: f for f in after}
    assert len(at) == len(after) and set(before) <= set(at)
    assert all(i.key.startswith("#slot:") for i in after if i.id not in set(before))  # all that may be added
    for f in after:
        lead = at[f.merged_into] if f.merged_into else f
        assert not lead.merged_into and f.list == lead.list and f.id in {m["id"] for m in lead.group["members"]}, f.title
        assert f is lead or _about(f) in lead.group["note"], f"{f.title} is not named in {lead.title}"
    assert sum(f.list == "main" and not f.merged_into for f in after) <= MAIN_MAX
    return after


def checked(path):
    from emc_advisor.board import load_board
    ctx = analysis.build_context(load_board(path), Setup())[0]
    return ctx, [f for c in ALL_CHECKS for f in c(ctx)]


def test_nothing_is_lost_where_nets_share_an_opening_or_a_slot(tmp_path):
    names = ["SPI_SCK", "I2S_BCLK", "SD_CLK", "/USB_D+", "/USB_D-", "/A/SPI_MOSI", "/B/SPI_MOSI"]
    after = nothing_lost(*checked(make(tmp_path, C4, SLOT4, [*(trace(n, 5 + 4 * i) for i, n in enumerate(names)), FAR], name="a")))
    assert sum(bool(f.merged_into) for f in after) >= 3  # there was something to merge
    after = nothing_lost(*checked(make(tmp_path, C4, WIDE, [CUTTER, down("SPI_SCK", 30), down("I2S_BCLK", 25), FAR], name="b")))
    assert sum(bool(f.merged_into) for f in after) >= 2


@pytest.mark.parametrize("path", BOARDS)
def test_nothing_is_lost_on(path):
    nothing_lost(*checked(path))
