"""Whose account the AI review uses. The page offers Anthropic's own browser sign-in (their program ``ant``) or a pasted key.

A pasted key stays in this process's memory: it is never written to a file, sent back to the page or put into a message. The browser sign-in
keeps its token where ``ant`` keeps it; the SDK finds it there, and we never read it."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

INSTALL = "curl -fsSL https://platform.claude.com/install/ant.sh | sh"
FRESH_S = 4
WAIT_S = 320  # the sign-in itself gives up after five minutes


class SignIn:
    def __init__(self) -> None:
        self._key = ""
        self._login: subprocess.Popen | None = None
        self._why = ""
        self._lock = threading.Lock()
        self._seen: tuple[float, tuple[bool, bool]] = (-1e9, (False, False))  # when ``ant`` was last asked, and what it said

    def _by_ant(self) -> tuple[bool, bool]:
        """(signed in, ``ant`` is there), asked again every few seconds at most: the page asks once a second."""
        if time.monotonic() - self._seen[0] > FRESH_S:
            ant = self.ant()
            self._seen = time.monotonic(), (bool(ant) and signed_in(_said([ant, "auth", "status"])), bool(ant))
        return self._seen[1]

    @staticmethod
    def ant() -> str:
        """Anthropic's program; "" if it is not there. Another program has the same name, so it is asked."""
        for p in (shutil.which("ant"), "~/.local/bin/ant", "/opt/homebrew/bin/ant", "/usr/local/bin/ant", "~/go/bin/ant"):
            f = Path(p).expanduser() if p else None
            if f and f.is_file() and os.access(f, os.X_OK) and "Credentials" in _said([str(f), "auth", "status"]):
                return str(f)
        return ""

    def state(self) -> dict:
        """{ready, how, ant, waiting, why, install}. ``how`` never holds a secret."""
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return {"ready": False, "how": "", "ant": False, "waiting": False, "why": "The AI review needs the optional extra: pip install -e '.[ai]'", "install": ""}
        with self._lock:
            waiting = self._login is not None and self._login.poll() is None
            if self._login is not None and not waiting:
                self._why = "" if self._login.returncode == 0 else "The sign-in did not finish. Try again, or run  ant auth login  in a terminal."
                self._login = None
        signed, there = self._by_ant()
        how = ("the key you pasted, until the advisor is closed" if self._key else "the key in this computer's environment" if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
               else "your Claude Console sign-in" if signed else "")
        return {"ready": bool(how), "how": how, "ant": there, "waiting": waiting, "why": self._why, "install": INSTALL}

    def start(self) -> None:
        """Opens the browser. ValueError if there is no ``ant``."""
        if not (ant := self.ant()):
            raise ValueError("Anthropic's sign-in program is not installed on this computer")
        with self._lock:
            if self._login is None or self._login.poll() is not None:
                self._why = ""
                self._login = subprocess.Popen([ant, "auth", "login"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                threading.Timer(WAIT_S, self._give_up, [self._login]).start()

    @staticmethod
    def _give_up(p: subprocess.Popen) -> None:
        if p.poll() is None:
            p.terminate()

    def paste(self, key: str) -> None:
        key = key.strip()
        if key and (not key.startswith("sk-ant-") or key.startswith("sk-ant-admin") or not key.isascii() or any(c.isspace() for c in key)):
            raise ValueError("That is not a Claude API key: it starts with sk-ant-api")
        self._key = key

    def client(self):
        import anthropic

        return anthropic.Anthropic(api_key=self._key) if self._key else anthropic.Anthropic()


def signed_in(status: str) -> bool:
    """Whether ``ant auth status`` names a credential in use. Only its block "Credentials" counts: a line "Credentials: <file>" stands above it even
    when nobody is signed in, and the blocks after it (base URL, organization) have active rows of their own."""
    rows = iter(status.splitlines())
    for x in rows:
        if x.strip() == "Credentials":
            break
    for x in rows:
        if x.strip() and not x[0].isspace():  # the next block
            break
        if "(active)" in x and "not logged in" not in x and "not configured" not in x:
            return True
    return False


def _said(cmd: list[str]) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
        return p.stdout + p.stderr
    except (OSError, subprocess.SubprocessError):
        return ""


def in_words(e: Exception) -> str:
    """An error of the SDK, for the user."""
    import anthropic

    if isinstance(e, anthropic.AuthenticationError):
        return "Claude refused the key or sign-in. Sign in again."
    if isinstance(e, anthropic.PermissionDeniedError):
        return "This account may not use the model. Check its workspace in the Claude Console."
    if isinstance(e, anthropic.RateLimitError):
        return "Claude is refusing more requests from this account for now. Try again in a few minutes."
    if isinstance(e, anthropic.BadRequestError):
        return f"Claude could not take the request: {e.message[:300]}"
    if isinstance(e, anthropic.APIStatusError):
        return f"Claude had a problem of its own ({e.status_code}). Try again later."
    if isinstance(e, anthropic.APIConnectionError):
        return "Claude could not be reached. Check the internet connection."
    if isinstance(e, TypeError) and "authentication" in str(e):
        return "Not signed in to Claude."
    return f"The review stopped with an error of ours ({type(e).__name__}: {str(e)[:200]})."
