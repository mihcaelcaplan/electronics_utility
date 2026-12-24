"""The trials of the AI review: nothing is billed that should not be, a budget holds, and chance is not called progress. Claude Code is played by
a small program that talks to our MCP server as the real one does; the API by claude.py."""

import concurrent.futures
import json
import random
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from boards import half_bridge
from claude import Claude
from test_review import finding, handed, look

pytest.importorskip("anthropic")
sys.path.insert(0, str(Path(__file__).parent.parent / "cloud/blind"))
import by_code  # noqa: E402
import tune  # noqa: E402
from emc_advisor.reviewer import Run  # noqa: E402

PLAYED = """#!{python}
import json, os, sys, urllib.request
here = os.environ["EMC_TEST_DIR"]
if sys.argv[1:] == ["auth", "status"]:
    print(open(here + "/status").read())
    sys.exit()
arg = lambda k: sys.argv[sys.argv.index(k) + 1]
seen = {{"env": dict(os.environ), "argv": sys.argv[1:], "prompt": sys.stdin.read(), "files": os.listdir("."), "console": os.listdir(os.environ["ANTHROPIC_CONFIG_DIR"]), "said": []}}
if "--mcp-config" in sys.argv:
    url = json.loads(arg("--mcp-config"))["mcpServers"]["emc"]["url"]
    def ask(id, method, params):
        body = json.dumps({{"jsonrpc": "2.0", "method": method, "params": params, **({{"id": id}} if id else {{}})}}).encode()
        raw = urllib.request.urlopen(urllib.request.Request(url, body, {{"Content-Type": "application/json"}})).read()
        return json.loads(raw)["result"] if raw else None
    ask(1, "initialize", {{"protocolVersion": "2025-06-18"}})
    ask(None, "notifications/initialized", {{}})
    seen["tools"] = ask(2, "tools/list", {{}})["tools"]
    for i, (name, data) in enumerate(json.load(open(here + "/calls")), 3):
        seen["said"].append(ask(i, "tools/call", {{"name": name, "arguments": data}}))
json.dump(seen, open(here + "/seen", "w"))
if os.path.exists(here + "/ends"):
    print(open(here + "/ends").read())
    sys.exit(1)
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "num_turns": 3, "total_cost_usd": 0.4, "structured_output": json.loads(os.environ.get("EMC_TEST_OUT", "null"))}}))
"""
SUBSCRIBED = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty"}


@pytest.fixture
def code(tmp_path_factory, monkeypatch):
    d = tmp_path_factory.mktemp("claude")
    (d / "claude").write_text(PLAYED.format(python=sys.executable))
    (d / "claude").chmod(0o755)
    (d / "status").write_text(json.dumps(SUBSCRIBED))
    monkeypatch.setenv("EMC_CLAUDE", str(d / "claude"))
    monkeypatch.setenv("EMC_TEST_DIR", str(d))
    return d


def test_claude_code_reviews_with_the_same_tools_and_nothing_else(code, tmp_path, monkeypatch):
    ex, run = look(tmp_path, half_bridge()), Run()
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_PROFILE", "CLAUDE_CODE_SIMPLE"):
        monkeypatch.setenv(k, "of-the-user")
    wrong, right = handed(ex, finding(problem="The gap is 7.31 mm.")), handed(ex, finding())
    (code / "calls").write_text(json.dumps([["measure", {"questions": ["rail: VIN"]}], ["picture", {"x0": 10, "y0": 5, "x1": 30, "y1": 20, "layer": "F.Cu"}], ["submit_review", wrong], ["submit_review", right]]))
    got, _ = by_code.review(ex, run, "claude-opus-5-6", "medium")
    seen = json.loads((code / "seen").read_text())
    assert got["findings"][0]["evidence"][0]["asked"] == "rail: VIN"
    assert "m1 [rail: VIN]" in seen["said"][0]["content"][0]["text"] and seen["said"][1]["content"][0]["type"] == "image"
    assert seen["said"][2]["isError"] and "7.31 mm" in seen["said"][2]["content"][0]["text"] and not seen["said"][3].get("isError")
    assert sum(s["kind"] == "sent back" for s in run.steps) == 1
    assert {t["name"] for t in seen["tools"]} == {"measure", "picture", "submit_review"} and "<brief>" in seen["prompt"]
    assert "of-the-user" not in json.dumps(seen["env"]) and not seen["console"] and not seen["files"]  # no key, no Console sign-in, nothing to look things up in
    assert seen["argv"][seen["argv"].index("--tools") + 1] == ""


@pytest.mark.parametrize("words, limit", [("You've hit your 5-hour limit · resets 9:50pm (Europe/Amsterdam)", True), ("You've hit your weekly limit", True), ("The server is busy. There is no limit to this", False)])
def test_a_used_up_subscription_ends_the_trial_and_a_hiccup_does_not(code, tmp_path, words, limit):
    (code / "calls").write_text("[]")
    (code / "ends").write_text(json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": words}))
    row = tune.review_one(str(half_bridge().save(tmp_path)), "code", "claude-opus-5-6", "medium", 1.0)
    assert row["status"] == "error" and row["stop"] is limit and words[:20] in row["error"]


@pytest.mark.parametrize("status", [{"loggedIn": False, "authMethod": "none"}, {**SUBSCRIBED, "authMethod": "console"}, {**SUBSCRIBED, "authMethod": "api_key"}, {**SUBSCRIBED, "apiProvider": "bedrock"}, {}])
def test_without_a_subscription_nothing_is_started(code, status):
    (code / "status").write_text(json.dumps(status))
    with pytest.raises(by_code.NotSignedIn):
        by_code.say("x", "y", "claude-sonnet-5-6", "low")
    assert not (code / "seen").exists()


# ---- matching and counting ------------------------------------------------------------

OWN = [{"n": 4, "problem": "no input capacitor", "where": "Q1", "measured": "20 mm", "importance": "must-fix", "refs": ["Q1"]}, {"n": 7, "problem": "thin trace", "where": "J1", "measured": "0.2 mm", "importance": "must-fix", "refs": ["J1"]},
       {"n": 9, "problem": "no ESD part", "where": "J2", "measured": "", "importance": "worth-fixing", "refs": ["J2"]}]
ENTRIES = [{"item": "a1", "title": "t", "nets": [], "refs": [], "verdict": "FALSE"}, {"item": "a2", "title": "t", "nets": [], "refs": [], "verdict": "TRUE-ACT"}]
FOUND = [{**finding(), "id": "r1"}, {**finding(), "id": "r2"}]
MATCHED = {"problems": [{"n": 4, "match": "same", "by": ["r1"]}, {"n": 7, "match": "part", "by": ["r2"]}, {"n": 9, "match": "no", "by": []}], "findings": [{"id": "r1", "repeats": []}, {"id": "r2", "repeats": ["a1"]}]}


def matched_by(how, out, code, monkeypatch):
    if how == "code":
        monkeypatch.setenv("EMC_TEST_OUT", json.dumps(out))
        return tune.match(OWN, ENTRIES, FOUND, "code")[0], (code / "seen").read_text()
    c = Claude(("end_turn", [{"type": "text", "text": json.dumps(out)}]))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", c.url)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-test")
    try:
        got, usd = tune.match(OWN, ENTRIES, FOUND, "api")
        assert usd > 0
        return got, json.dumps(c.asked)
    finally:
        c.close()


@pytest.mark.parametrize("how", ["code", "api"])
def test_a_match_is_counted_by_the_graders_words(how, code, monkeypatch):
    got, sent = matched_by(how, MATCHED, code, monkeypatch)
    assert "TRUE-ACT" not in sent and "must-fix" not in sent.replace("must_fix", "")  # it is not told how anything was graded
    row = {"status": "ok", "matched": got, "review": {"findings": [{**f, "unproven": []} for f in FOUND]}, "asked": [], "steps": [], "usd": 0.4, "seconds": 1}
    s = tune.score(row, OWN, ENTRIES)
    assert s["must"] == [1.0, 0.5] and s["worth"] == [0.0] and (s["wrong"], s["act"]) == (1, 0)


@pytest.mark.parametrize("bad", [{"problems": MATCHED["problems"][:2]}, {"problems": [{"n": 4, "match": "same", "by": []}, *MATCHED["problems"][1:]]}, {"problems": [{"n": 4, "match": "same", "by": ["r9"]}, *MATCHED["problems"][1:]]},
                                 {"findings": MATCHED["findings"][:1]}, {"findings": [{"id": "r1", "repeats": ["zz"]}, MATCHED["findings"][1]]}])
def test_a_matching_that_does_not_fit_is_not_counted(bad, code, monkeypatch):
    with pytest.raises(ValueError):
        matched_by("code", {**MATCHED, **bad}, code, monkeypatch)


def test_a_review_that_found_nothing_counts_as_nothing_found():
    got, usd = tune.match(OWN, ENTRIES, [], "code")  # and nobody has to be asked for that
    assert usd == 0 and {p["match"] for p in got["problems"].values()} == {"no"}


def test_every_board_is_in_one_half():
    dev, test = set(tune.boards("dev")), set(tune.boards("test"))
    assert dev and test and not dev & test and min(len(dev), len(test)) > 0.6 * max(len(dev), len(test))


def drawn(share: float, seed: int, n: int = 20) -> dict:
    r = random.Random(seed)
    return {f"b{i}": [{"must": [float(r.random() < share)]}] for i in range(n)}


def test_chance_is_not_called_progress():
    """Two draws of the same review: of 100 such pairs, few may look like a change. A review that finds everything where the old one finds little is one."""
    called = sum((g := tune.gain(drawn(0.5, 2 * k), drawn(0.5, 2 * k + 1), "must", 400))[1] > 0 or g[2] < 0 for k in range(100))
    assert called <= 15
    d, lo, hi, n = tune.gain(drawn(0.2, 1), drawn(1.0, 2), "must")
    assert lo > 0.4 and n == 20 and lo <= d <= hi


@pytest.fixture
def trial(monkeypatch, tmp_path):
    """Runs a trial whose reviews are played by a function; gives (exit code, [(board, file)])."""
    import hashlib

    import replay

    from emc_advisor import graded

    board, done, lock = half_bridge().save(tmp_path), [], threading.Lock()
    monkeypatch.setattr(tune, "KEPT", tmp_path / "kept")
    monkeypatch.setattr(tune.concurrent.futures, "ProcessPoolExecutor", lambda n, *a, **k: concurrent.futures.ThreadPoolExecutor(n))
    monkeypatch.setattr(graded, "file_of", lambda s: board)
    monkeypatch.setattr(replay, "recorded", lambda: dict.fromkeys(tune.boards("dev"), hashlib.sha256(board.read_bytes()).hexdigest()))
    monkeypatch.setattr(by_code, "signed_in", lambda: None)

    def go(paid: float, **kw):
        def one(slug, path, file, *a):
            time.sleep(0.01)
            with lock:
                done.append((slug, Path(file).name))
            return {"status": "ok", "paid": paid}

        monkeypatch.setattr(tune, "one", one)
        a = {"name": "t", "by": "code", "budget": None, "per_review": 1.5, "half": "dev", "slugs": [], "reps": 1, "jobs": 4, "tree": str(tune.ROOT), "effort": "medium", "model": "claude-opus-5-6"}
        return tune.run(SimpleNamespace(**{**a, **kw})), done

    return go


def test_the_budget_holds_when_every_review_costs_the_most(trial):
    """Several run at once, and each may pass its own limit with its last answer."""
    code, done = trial(1.5 + tune.OVER, by="api", budget=10.0)
    assert code == 1 and done and len(done) * (1.5 + tune.OVER) <= 10


@pytest.mark.parametrize("reps, jobs", [(1, 1), (3, 4)])
def test_every_board_is_reviewed_exactly_as_often_as_asked(trial, reps, jobs):
    code, done = trial(0.0, reps=reps, jobs=jobs)
    assert code == 0 and sorted(done) == sorted((s, f"{s}.{n}.json") for s in tune.boards("dev") for n in range(1, reps + 1))
