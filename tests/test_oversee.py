"""What Claude says to the rule checks' findings, and what the user makes of it. The review stands whatever happens after it; no finding is left out in
silence; and what the user decided is not lost to what Claude still writes."""

import json

import pytest
from boards import half_bridge
from claude import Claude, call
from test_review import KEY, ended, finding, handed, signed  # noqa: F401

anthropic = pytest.importorskip("anthropic")
from emc_advisor.analysis import analyse  # noqa: E402
from emc_advisor.brief import explorer  # noqa: E402
from emc_advisor.oversee import from_review, judging, left  # noqa: E402
from emc_advisor.review_routes import keep, kept, make, store  # noqa: E402
from emc_advisor.reviewer import Run  # noqa: E402


@pytest.fixture
def board(tmp_path):
    path = half_bridge().save(tmp_path)
    return path, analyse(path)[1]


def with_claude(path, result, *turns, run=None):
    c = Claude(*turns)
    try:
        return c, make(path, result, anthropic.Anthropic(api_key="sk-ant-api-test", base_url=c.url, max_retries=0), run or Run())
    finally:
        c.close()


def hand_in(path, result, *fs, **kw):
    data = handed(explorer(path, result), *(fs or (finding(evidence=["brief"]),)), **kw)
    return "tool_use", [call("submit_review", data)]


def notes(path, result) -> list[str]:
    """What it has to go through: here all, for the review of this file takes none over. Those below the main list come first."""
    fs = left(explorer(path, result), {})
    return [f["id"] for f in sorted(fs, key=lambda f: f["list"] == "main")]


def judged(ids, verdict="skip", **kw):
    return "tool_use", [call("judge", {"verdicts": [{"ids": [f"f:{i}" for i in ids], "verdict": verdict, "finding": "", "reason": "static", **kw}]})]


DRAW = ("tool_use", [call("draw", {"finding": "r1", "problem": ["bad: C1"], "fix": ["move: C1 26,11"]}), call("done", {}, "toolu_2")])


def test_every_rule_finding_has_a_word_and_every_finding_a_picture(board):
    path, result = board
    todo = notes(path, result)
    assert todo, "the board of this test needs findings below the main list"
    c, got = with_claude(path, result, hand_in(path, result), judged(todo), DRAW)
    assert "unfinished" not in got and kept(store(path))["review"]["verdicts"] == got["verdicts"]
    assert {f["id"] for f in result["findings"] if not f.get("merged_into")} <= set(got["verdicts"])
    d = got["findings"][0]["drawn"]
    assert d["problem"]["shapes"] and d["fix"]["shapes"] and d["problem"]["bbox"][0] < d["problem"]["bbox"][2]
    assert got["turns"] == 3 and got["usd"] > 0  # what comes after the review is counted too


def test_what_is_left_out_is_asked_for_and_then_shown_as_not_judged(board):
    path, result = board
    todo = notes(path, result)
    c, got = with_claude(path, result, hand_in(path, result), *[judged(todo[1:])] * 3, DRAW)
    back = json.dumps(c.asked[2]["messages"][-1])
    assert f"f:{todo[0]}" in back and todo[0] not in got["verdicts"] and set(todo[1:]) <= set(got["verdicts"])


@pytest.mark.parametrize("bad", [{"ids": ["f:nope"]}, {"verdict": "part", "finding": "r9"}, {"verdict": "look", "reason": " "}])
def test_a_verdict_on_nothing_is_not_taken(board, bad):
    ex, said = explorer(*board), {}
    todo = left(ex, {})
    (_, judge), done = judging(ex, Run(), {"summary": "", "findings": [{"id": "r1"}]}, todo, said)
    with pytest.raises(ValueError):
        judge.call({"verdicts": [{"ids": [f"f:{todo[0]['id']}"], "verdict": "skip", "finding": "", "reason": "x", **bad}]})
    assert not said and not done()


def test_the_reviews_own_word_comes_first():
    """Taken into a finding is more than set aside, and the more important finding has it."""
    got = {"findings": [{"id": "r1", "tool_findings": ["a"]}, {"id": "r2", "tool_findings": ["a", "b"]}], "set_aside": [{"id": "b", "reason": "x"}, {"id": "c", "reason": "slow"}]}
    said = from_review(got)
    assert (said["a"]["finding"], said["b"]["finding"], said["c"]["verdict"], said["c"]["reason"]) == ("r1", "r2", "skip", "slow")


@pytest.mark.parametrize("turns", [[500], ["judged", 500], ["stop"]])
def test_the_review_stands_whatever_happens_after_it(board, turns):
    path, result = board
    run = Run()

    def stop(body):
        run.stop = True
        return "end_turn", []

    c, got = with_claude(path, result, hand_in(path, result), *[judged(notes(path, result)) if t == "judged" else stop if t == "stop" else t for t in turns], run=run)
    now = kept(store(path))["review"]
    assert now["findings"][0]["title"] == finding()["title"] and now["unfinished"] and got["unfinished"]


def test_what_the_review_had_no_room_for_can_still_be_worth_a_look(board):
    """It set all of the main list aside. Asked again, with its reason, it may say better; what it took over is not asked again."""
    path, result = board
    main = [f["id"] for f in result["findings"] if f["list"] == "main" and not f["merged_into"]]
    c, got = with_claude(path, result, hand_in(path, result), judged(notes(path, result), "look", reason="add 1 uF"), DRAW)
    assert "you set it aside: slow" in json.dumps(c.asked[1]["messages"][0]) and {got["verdicts"][i]["verdict"] for i in main} == {"look"}
    assert not {f["id"] for f in left(explorer(path, result), {main[0]: {"verdict": "part"}})} & {main[0]}


def test_a_decision_made_while_claude_still_draws_is_kept(board):
    path, result = board

    def user_acts(body):
        keep(store(path), lambda was: {"dismissed": {"r1": {"reason": "by design", "at": 1}}})
        return DRAW

    with_claude(path, result, hand_in(path, result), judged(notes(path, result)), user_acts)
    now = kept(store(path))
    assert now["dismissed"]["r1"]["reason"] == "by design" and now["review"]["findings"][0]["drawn"]
    with_claude(path, result, hand_in(path, result), 500)
    assert not kept(store(path))["dismissed"]  # r1 of another review is another finding


def test_deciding_over_http(signed, tmp_path):  # noqa: F811
    app, c = signed
    path = half_bridge().save(tmp_path)
    app.open(path)
    assert app.call("POST", "/api/review/decide", {"action": "dismiss", "id": "r1", "reason": "x"})[0] == 404  # no review yet
    app.ok("POST", "/api/review/key", {"key": KEY})
    c.turns = [lambda body: hand_in(path, app.ok("GET", "/api/analysis"))]
    app.ok("POST", "/api/review/start", {"consent": True})
    some = next(iter(ended(app)["review"]["verdicts"]))
    assert app.call("POST", "/api/review/decide", {"action": "dismiss", "id": "r1"})[0] == 422  # a reason is needed, as for a waiver
    app.ok("POST", "/api/review/decide", {"action": "dismiss", "id": "r1", "reason": "by design"})
    app.ok("POST", "/api/review/decide", {"action": "raise", "id": some})
    got = app.ok("GET", "/api/review")
    assert got["dismissed"]["r1"]["reason"] == "by design" and got["raised"] == [some]
    assert all(f["decision"] is None for f in app.ok("GET", "/api/analysis")["findings"])  # Claude's word alone decides nothing
    app.ok("POST", "/api/review/decide", {"action": "restore", "id": "r1"})
    app.ok("POST", "/api/review/decide", {"action": "lower", "id": some})
    got = app.ok("GET", "/api/review")
    assert not got["dismissed"] and not got["raised"]
