"""Only this server's own page, the Vite dev page and local programs may use the API: not other web pages."""

from __future__ import annotations

import http.client
import json
import threading
import time

import pytest
import uvicorn

from emc_advisor import server

SWITCH = "/api/kicad/switch/confirm"  # changes state and needs no body


@pytest.fixture()
def port(monkeypatch):
    """A real server on a free port: the Host check depends on the port it listens on."""
    monkeypatch.setattr(server, "state", server.State())
    s = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=0, log_level="error"))
    t = threading.Thread(target=s.run, daemon=True)
    t.start()
    for _ in range(500):
        if s.started:
            break
        time.sleep(0.01)
    yield s.servers[0].sockets[0].getsockname()[1]
    s.should_exit = True
    t.join(5)


def ask(port, method, path, host=None, body=None, **headers):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {k.replace("_", "-"): v for k, v in headers.items()}
    if body is not None:
        h["Content-Type"] = "application/json"
    c.request(method, path, body=body, headers={"Host": host or f"127.0.0.1:{port}", **h})
    r = c.getresponse()
    out = r.status, r.read(), dict(r.getheaders())
    c.close()
    return out


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": "http://127.0.0.1:1"}, {"Origin": "http://localhost.evil.example"},
    {"Sec_Fetch_Site": "cross-site"}, {"Origin": "https://evil.example", "Sec_Fetch_Site": "cross-site"},
])
def test_another_page_cannot_change_anything(port, headers):
    status, _, h = ask(port, "POST", SWITCH, **headers)
    assert status == 403
    assert not any(k.lower().startswith("access-control") for k in h)


@pytest.mark.parametrize("path", ["/api/status", "/", "/assets/x.js", "/api/openapi.json", "/api/docs", "/nothing"])
@pytest.mark.parametrize("host", ["evil.example", "evil.example:{port}", "127.0.0.1:1", "127.0.0.1", "localhost.evil.example:{port}", "127.0.0.1:{port}@evil.example"])
def test_a_foreign_host_name_reaches_nothing(port, path, host):
    assert ask(port, "GET", path, host=host.format(port=port))[0] == 403


def test_a_foreign_host_name_cannot_post_as_its_own_origin(port):
    h = f"evil.example:{port}"
    assert ask(port, "POST", SWITCH, host=h, Origin=f"http://{h}", Sec_Fetch_Site="same-origin")[0] == 403


@pytest.mark.parametrize("name", ["127.0.0.1", "localhost", "LOCALHOST", "[::1]"])
def test_the_page_itself_works(port, name):
    h = f"{name}:{port}"
    assert ask(port, "GET", "/api/status", host=h, Sec_Fetch_Site="same-origin")[0] == 200
    assert ask(port, "GET", "/api/status", host=h, Sec_Fetch_Site="cross-site")[0] == 200  # a link to the page
    assert ask(port, "POST", SWITCH, host=h, Origin=f"http://{h.lower()}", Sec_Fetch_Site="same-origin")[0] not in (403, 500)


def test_the_dev_page_works_through_its_proxy(port):
    for name in ("127.0.0.1", "localhost"):  # Vite puts this server's address in Host and leaves Origin alone
        assert ask(port, "POST", SWITCH, Origin=f"http://{name}:5173", Sec_Fetch_Site="same-origin")[0] not in (403, 500)


def test_a_script_without_an_origin_works(port):
    assert ask(port, "GET", "/api/status")[0] == 200
    assert ask(port, "POST", SWITCH)[0] not in (403, 500)
    assert ask(port, "POST", "/api/open", body=json.dumps({"path": "/nowhere.kicad_pcb"}))[0] not in (403, 500)
