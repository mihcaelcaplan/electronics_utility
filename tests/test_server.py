"""Who may talk to the server? The design is private, and the server can write to the user's board, so only the user's own page and
programs on this computer get in. Any web page the user visits can send requests to 127.0.0.1."""

import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from boards import CLOCK_ROLES, clock_board


def test_only_this_computer(app):
    """The server refuses to listen to the network at all."""
    p = subprocess.run([sys.executable, "-m", "emc_advisor", "serve", "--host", "0.0.0.0", "--port", "0"], capture_output=True, timeout=120, cwd=Path(__file__).parent.parent)
    assert p.returncode != 0


@pytest.mark.parametrize("host", ["evil.example", "evil.example:{port}", "127.0.0.1.evil.example:{port}", "127.0.0.1:1"])
def test_foreign_names_are_refused(app, tmp_path, host):
    """A foreign name that points at 127.0.0.1 (DNS rebinding) would let its page read the board. Reading is refused too."""
    app.open(clock_board().save(tmp_path))
    for path in ("/api/board", "/api/analysis", "/api/status", "/"):
        assert app.call("GET", path, headers={"Host": host.format(port=urlsplit(app.url).port)})[0] == 403


@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": "http://127.0.0.1:1"}, {"Origin": "http://localhost.evil.example"}, {"Sec-Fetch-Site": "cross-site"}])
def test_other_pages_change_nothing(app, tmp_path, headers):
    """Another web page asks for a change in the user's name: refused before anything happens."""
    board = clock_board().save(tmp_path, roles=CLOCK_ROLES)
    app.open(board)
    files = {f: f.read_bytes() for f in tmp_path.iterdir()}
    for path, body in (("/api/setup", {"enclosure": "metal"}), ("/api/open", {"path": str(board)}), ("/api/batch/apply", {"target": "board"}), ("/api/check/cancel", None)):
        assert app.call("POST", path, body, headers)[0] == 403
    assert {f: f.read_bytes() for f in tmp_path.iterdir()} == files


def test_the_page_itself_and_scripts_get_in(app, tmp_path):
    """The guard must not lock out the page or a script on this computer."""
    app.open(clock_board().save(tmp_path))
    port = urlsplit(app.url).port
    for origin in ({}, {"Origin": app.url}, {"Origin": f"http://localhost:{port}", "Host": f"localhost:{port}"}):
        assert app.call("POST", "/api/setup", {"enclosure": "metal"}, origin)[0] == 200


@pytest.mark.parametrize("path", ["/assets/../../../pyproject.toml", "/assets/%2e%2e/%2e%2e/%2e%2e/pyproject.toml", "/assets//etc/passwd", "/assets/..%2f..%2f..%2fREADME.md"])
def test_files_outside_the_page(app, path):
    """The page's own files are served, and no others."""
    assert app.call("GET", path)[0] in (400, 404)


@pytest.mark.parametrize("name", ["../secret.zip", "/etc/passwd", ".."])
def test_names_that_lead_out_of_the_board_folder(app, tmp_path, name):
    """Where the name of a file beside the board is asked for, a path that leads elsewhere is refused."""
    (tmp_path / "secret.zip").write_bytes(b"PK")
    app.open(clock_board().save(tmp_path / "p"))
    assert app.call("POST", "/api/fab/export/show", {"name": name})[0] == 404


def test_a_window_that_shows_another_board(app, tmp_path):
    """Two windows, one board each: what is clicked in the old window must not land on the new board."""
    a, b = clock_board().save(tmp_path / "a", roles=CLOCK_ROLES), clock_board().save(tmp_path / "b", roles=CLOCK_ROLES)
    app.open(a)
    app.open(b)
    side = b.with_name("board.emc-advisor.json")
    before = side.read_bytes()
    assert app.call("POST", "/api/setup", {"enclosure": "metal"}, {"X-Board": str(a.resolve())})[0] == 412
    assert side.read_bytes() == before
