"""Grading what nobody has graded: the grader does not learn what is known or how sure the review was, it looks at the board before it reads
the list, and it grades all of it. Claude Code is played by the small program of test_tune.py."""

import json

import pytest
from boards import half_bridge
from test_tune import code  # noqa: F401  the fixture

import grade  # noqa: E402  its folder is on the path since test_tune
import tune  # noqa: E402

LIST = [{"kind": "new", "id": "g1", "text": {"title": "One", "problem": "p", "action": "a"}, "ids": ["1.r1"], "reviews": 1, "must": 1, "check": 0},
        {"kind": "rule", "id": "g2", "text": {"title": "Two", "problem": "", "action": "b"}, "known": "FALSE", "second": "", "item": "x#1"}]
GOOD = [{"id": g, "verdict": "TRUE-ACT", "remedy": "helps", "note": "n"} for g in ("g1", "g2")]


@pytest.fixture
def board(tmp_path):
    return str(half_bridge().save(tmp_path))


def said(d) -> list[dict]:
    return json.loads((d / "seen").read_text())["said"]


def test_the_grader_reads_the_list_only_after_its_own_look_and_never_what_is_known(code, board):  # noqa: F811
    (code / "calls").write_text(json.dumps([("submit_grades", {"grades": GOOD}), ("worst", {"problems": []}), ("submit_grades", {"grades": GOOD[:1]}), ("submit_grades", {"grades": GOOD})]))
    got = grade.judge(board, LIST, "claude-opus-5-6", "medium")
    early, shown, half, _ = said(code)
    assert early.get("isError") and half.get("isError")
    assert {"g1", "g2"} == set(got["grades"])
    assert json.loads(shown["content"][0]["text"]) == [{"id": "g1", "title": "One", "problem": "p", "action": "a"}, {"id": "g2", "title": "Two", "action": "b"}]
    prompt = json.loads((code / "seen").read_text())["prompt"]
    assert "STATIC" not in prompt and "One" not in prompt


def test_a_finding_counts_as_ungraded_only_if_it_matches_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(tune, "KEPT", tmp_path)
    f = lambda i: {"id": i, "title": i, "problem": "", "action": "", "refs": [], "nets": [], "importance": "must_fix", "confidence": "sure"}  # noqa: E731
    row = {"slug": "b", "status": "ok", "review": {"findings": [f("r1"), f("r2"), f("r3"), f("r4")]},
           "matched": {"problems": {"1": {"match": "same", "by": ["r1"]}, "2": {"match": "part", "by": ["r2"]}}, "repeats": {"r1": [], "r2": [], "r3": ["b#1"], "r4": []}}}
    (tmp_path / "t").mkdir()
    for n in (1, 2):
        (tmp_path / f"t/b.{n}.json").write_text(json.dumps(row))
    new, sure = grade.ungraded("t")["b"]
    assert [x["title"] for x in new] == ["r4", "r4"] and [x["title"] for x in sure] == ["r1", "r1"]
    assert len({x["id"] for x in new + sure}) == 4 and {x["of"] for x in new} == {1, 2}


def test_groups_lose_and_double_no_finding(code, monkeypatch):  # noqa: F811
    fs = [{"id": i, "title": i, "problem": "", "action": "", "refs": [], "nets": []} for i in ("1.r1", "2.r1", "3.r2")]
    monkeypatch.setattr(grade.by_code, "say", lambda *a, **k: {"structured_output": {"groups": [["1.r1", "2.r1"]]}})
    with pytest.raises(ValueError):
        grade.groups(fs)
    monkeypatch.setattr(grade.by_code, "say", lambda *a, **k: {"structured_output": {"groups": [["1.r1", "2.r1"], ["3.r2"]]}})
    assert grade.groups(fs) == [["1.r1", "2.r1"], ["3.r2"]]
