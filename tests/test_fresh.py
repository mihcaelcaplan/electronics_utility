"""The check on boards nobody chose: what it counts must follow from what the graders said, and the graders must not see where an entry is from."""

import json
import pathlib
import sys

from boards import half_bridge

sys.path.insert(0, str(pathlib.Path(__file__).parents[1] / "cloud/blind"))
import fresh  # noqa: E402

FOUND = {"id": "F1", "importance": "must_fix", "title": "C1 is far", "problem": "20 mm", "action": "Move it.", "why": "secret reason"}


def played(monkeypatch, seen):
    monkeypatch.setattr(fresh.tune, "review_one", lambda *a: {"status": "ok", "review": {"findings": [FOUND]}})

    def judge(path, pack, model, effort):
        seen.append(pack)
        return {"worst": [{"problem": "C1 is far", "where": "C1", "measured": "20 mm", "importance": "must-fix"}, {"problem": "no fuse", "where": "J1", "measured": "0", "importance": "must-fix"}],
                "grades": {x["id"]: {"verdict": "TRUE-ACT" if x["kind"] == "ai" or "opus" in model else "FALSE", "remedy": "helps", "note": ""} for x in pack}}

    monkeypatch.setattr(fresh.grade, "judge", judge)
    monkeypatch.setattr(fresh.tune, "match", lambda own, taken, found, by: ({"problems": {"0": {"match": "same", "by": [f["id"] for f in found if f["title"] == "C1 is far"]}, "1": {"match": "no", "by": []}}}, 0))


def test_the_count_says_what_the_graders_said(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fresh, "KEPT", tmp_path)
    seen = []
    played(monkeypatch, seen)
    board = half_bridge().save(tmp_path)
    row = fresh.one("b", str(board), str(tmp_path / "t" / "b.board.json"))
    assert "error" not in row, row
    rules = [x for x in row["pack"] if x["kind"] == "rule"]
    assert rules and len(row["pack"]) == len(rules) + 1 and all("why" not in x["text"] for x in row["pack"])
    fresh.show(["t"])
    said = capsys.readouterr().out
    line = lambda name: next(x for x in said.splitlines() if x.strip().startswith(name)).split()  # noqa: E731
    assert line("review")[1:4] == ["1", "1.0", "100%"]
    assert line("rules")[1:5] == [str(len(rules)), f"{len(rules):.1f}", "0%", "100%"] and line("rules")[6] == str(len(rules))
    assert "of 4 must-fix problems the graders named first: 50% found by review or rules" in said


def test_what_is_done_is_not_paid_for_twice(tmp_path, monkeypatch):
    seen = []
    played(monkeypatch, seen)
    board, kept = half_bridge().save(tmp_path), tmp_path / "t" / "b.board.json"
    first = fresh.one("b", str(board), str(kept))
    monkeypatch.setattr(fresh.tune, "review_one", None)
    monkeypatch.setattr(fresh.grade, "judge", None)
    again = fresh.one("b", str(board), str(kept))
    assert again["pack"] == first["pack"] == json.loads(kept.read_text())["pack"] and len(seen) == 2
