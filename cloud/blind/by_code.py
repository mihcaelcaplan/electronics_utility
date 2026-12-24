"""Claude Code in the place of the API, for the trials of tune.py: it uses the user's Claude subscription and no API credit.

The reviewer gets what it gets over the API: the same system prompt, the same brief and the same three tools, here as an MCP server of this
process. It has no other tool, no settings, no memory and an empty folder, so it cannot look up how a board was graded. What differs: Claude Code
adds a few lines of its own, and the limits in dollars do not apply. So a version that looks better here is confirmed over the API.

It runs only with a sign-in to a Claude subscription, and never sees the keys and the Console sign-in of this computer: those would be billed."""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LONGEST = 1500  # seconds for one review


class NotSignedIn(RuntimeError):
    """Nothing can be done until the user has signed in."""


class Failed(RuntimeError):
    """Claude Code gave no usable answer."""


def program() -> str:
    for p in (os.environ.get("EMC_CLAUDE"), "~/.local/bin/claude", shutil.which("claude")):
        if p and os.access(q := os.path.expanduser(p), os.X_OK):
            return q
    raise NotSignedIn("Claude Code (the program claude) is not on this computer")


def surroundings(nothing: str) -> dict:
    """Only what it needs. Everything about Anthropic or an outer Claude Code session stays out, and ``nothing``, an empty folder, stands where
    the Console sign-in of ``ant`` would be looked for."""
    keep = {k: v for k, v in os.environ.items() if k in ("HOME", "USER", "LOGNAME", "PATH", "TMPDIR", "LANG", "SHELL") or k.startswith(("LC_", "EMC_TEST_"))}
    return {**keep, "ANTHROPIC_CONFIG_DIR": nothing, "MCP_TIMEOUT": "60000", "MCP_TOOL_TIMEOUT": "300000", "DISABLE_AUTOUPDATER": "1"}


class LimitReached(NotSignedIn):
    """The subscription's limit is used up: every further review would fail the same way. What is done stays; the same command goes on later."""


def signed_in() -> None:
    """NotSignedIn unless Claude Code uses a Claude subscription."""
    with tempfile.TemporaryDirectory() as d:
        p = subprocess.run([program(), "auth", "status"], capture_output=True, text=True, timeout=60, env=surroundings(d), cwd=d, stdin=subprocess.DEVNULL)
    try:
        got = json.loads(p.stdout)
    except ValueError:
        got = {}
    if not got.get("loggedIn"):
        raise NotSignedIn("Claude Code is not signed in. In a terminal:  claude auth login")
    if got.get("authMethod") != "claude.ai" or got.get("apiProvider") != "firstParty":
        raise NotSignedIn(f"Claude Code is signed in by {got.get('authMethod')}, which may be billed as API use. For the subscription:  claude auth login --claudeai")


def say(prompt: str, system: str, model: str, effort: str, *more: str, tools: list[str] = ()) -> dict:
    """One conversation, to its end. The result as Claude Code reports it."""
    signed_in()  # each time: a sign-in can run out in the middle of a long trial
    with tempfile.TemporaryDirectory() as d:
        nothing, empty = pathlib.Path(d, "nothing"), pathlib.Path(d, "empty")
        nothing.mkdir()
        empty.mkdir()
        cmd = [program(), "-p", "--output-format", "json", "--model", model, "--effort", effort, "--system-prompt", system, "--tools", "", "--strict-mcp-config", "--setting-sources", "",
               "--no-session-persistence", *(["--allowedTools", ",".join(tools)] if tools else []), *more]
        try:
            p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=LONGEST, env=surroundings(str(nothing)), cwd=empty)
        except subprocess.TimeoutExpired:
            raise Failed(f"no answer after {LONGEST} s") from None
    try:
        got = json.loads(p.stdout)
        got = got[-1] if isinstance(got, list) else got
    except ValueError:
        raise Failed(f"ended with {p.returncode}: {(p.stderr or p.stdout)[-300:]}") from None
    if got.get("is_error") and re.search(r"\b(hit|reached) your\b.*\blimit\b", str(got.get("result"))):
        raise LimitReached(str(got["result"])[:200])
    if got.get("is_error") or got.get("subtype") != "success":
        raise Failed(f"{got.get('subtype')}: {str(got.get('result') or got.get('errors'))[:300]}")
    return got


@contextlib.contextmanager
def served(tools: list):
    """The review's own tools as an MCP server on this computer, behind an address nobody can guess. Yields the configuration for Claude Code."""
    by, path, one_at_a_time = {t.name: t for t in tools}, f"/{secrets.token_urlsafe(24)}", threading.Lock()

    def answer(m: dict) -> dict:
        what, p = m["method"], m.get("params") or {}
        if what == "initialize":
            return {"result": {"protocolVersion": p.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}}, "serverInfo": {"name": "emc", "version": "1"}}}
        if what == "ping":
            return {"result": {}}
        if what == "tools/list":
            return {"result": {"tools": [{"name": t.name, "description": d["description"], "inputSchema": d["input_schema"]} for t in tools for d in [t.to_dict()]]}}
        if what != "tools/call" or p.get("name") not in by:
            return {"error": {"code": -32601, "message": "there is no such thing"}}
        try:
            with one_at_a_time:  # an explorer is not for two threads at once
                got = by[p["name"]].call(p.get("arguments") or {})
        except ValueError as e:  # as over the API: wrong input, or a review that was not taken
            return {"result": {"isError": True, "content": [{"type": "text", "text": str(e)[:3000]}]}}
        except Exception as e:
            return {"result": {"isError": True, "content": [{"type": "text", "text": f"that failed here ({type(e).__name__}); go on without it"}]}}
        blocks = [{"type": "text", "text": got}] if isinstance(got, str) else [{"type": "image", "data": b["source"]["data"], "mimeType": b["source"]["media_type"]} if b["type"] == "image" else b for b in got]
        return {"result": {"content": blocks}}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def reply(self, code: int, body: bytes = b"") -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply(405)

        do_DELETE = do_GET

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path != path:
                return self.reply(404)
            m = json.loads(raw)
            if "id" not in m:
                return self.reply(202)
            self.reply(200, json.dumps({"jsonrpc": "2.0", "id": m["id"], **answer(m)}).encode())

    class Server(ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            if not isinstance(sys.exc_info()[1], ConnectionError):  # Claude Code hung up: at its end, or because its time was over, which its caller reports
                super().handle_error(request, client_address)

    server = Server(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield {"mcpServers": {"emc": {"type": "http", "url": f"http://127.0.0.1:{server.server_address[1]}{path}"}}}
    finally:
        server.shutdown()
        server.server_close()


def review(ex, run, model: str, effort: str) -> tuple[dict, dict]:
    """(the finished review, what Claude Code reports). Failed if nothing was handed in."""
    from emc_advisor import reviewer
    from emc_advisor.brief import brief
    from emc_advisor.explore import Answer, numbers

    text, box = brief(ex), {}
    tools = reviewer.tools_for(ex, run, box, Answer("brief", "brief", text, numbers=numbers(text)))
    with served(tools) as config:
        got = say(f"Review this board.\n\n<brief>\n{text}\n</brief>", reviewer.SYSTEM, model, effort, "--mcp-config", json.dumps(config), tools=[f"mcp__emc__{t.name}" for t in tools])
    if "review" not in box:
        raise Failed("it ended without handing in a review")
    return box["review"], got
