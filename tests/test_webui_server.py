import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient

from agent_sandbox.engine import ComposeProject, EngineError
from agent_sandbox.session import Session, SessionRegistry
from agent_sandbox.webui.server import COOKIE, create_app

TOKEN = "s3cret-token"  # noqa: S105
ACCESS_LOG = """\
1793872474.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT pypi.org:443 - HIER_NONE/- text/html
1793872476.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT github.com:443 - HIER_NONE/- text/html
"""

AiohttpClient = Callable[..., Awaitable[TestClient[Any, Any]]]


@pytest.fixture
def registry(live_session: Session, tmp_path: Path) -> SessionRegistry:
    return SessionRegistry(tmp_path / "state" / "agent-sandbox" / "sessions")


@pytest.fixture
def access_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: ACCESS_LOG)


@pytest.fixture
async def anon(aiohttp_client: AiohttpClient, registry: SessionRegistry) -> TestClient[Any, Any]:
    return await aiohttp_client(create_app(registry, TOKEN))


@pytest.fixture
async def client(anon: TestClient[Any, Any]) -> TestClient[Any, Any]:
    response = await anon.get(f"/?token={TOKEN}", allow_redirects=False)
    assert response.status == 303
    return anon


async def test_token_in_url_sets_cookie_and_redirects(anon: TestClient[Any, Any]) -> None:
    response = await anon.get(f"/?token={TOKEN}", allow_redirects=False)
    assert response.headers["Location"] == "/"
    cookie = response.cookies[COOKIE]
    assert cookie["httponly"]
    assert cookie["samesite"] == "Strict"


async def test_requests_without_token_are_refused(anon: TestClient[Any, Any]) -> None:
    assert (await anon.get("/")).status == 401
    assert (await anon.get("/?token=wrong")).status == 401
    assert (await anon.get("/api/sessions")).status == 401
    assert (await anon.post("/api/sessions/abcd1234/allow", json={"destinations": ["x.com"]})).status == 401


@pytest.mark.parametrize(
    "path",
    [
        "/static/app.js",
        "/static/terminal.js",
        "/static/style.css",
        "/static/vendor/xterm.mjs",
        "/static/vendor/xterm.css",
        "/static/vendor/addon-fit.mjs",
        "/static/vendor/fonts/barlow-semi-condensed-latin-400-normal.woff2",
    ],
)
async def test_static_files_need_no_token(anon: TestClient[Any, Any], path: str) -> None:
    assert (await anon.get(path)).status == 200


async def test_index_references_existing_files(client: TestClient[Any, Any]) -> None:
    html = await (await client.get("/")).text()
    for path in re.findall(r'(?:href|src)="(/static/[^"]+)"', html):
        assert (await client.get(path)).status == 200, path


async def test_foreign_host_header_is_refused(client: TestClient[Any, Any]) -> None:
    # A DNS rebinding attack reaches us under the attacker's host name
    response = await client.get("/api/sessions", headers={"Host": "evil.example:8080"})
    assert response.status == 403


async def test_cross_origin_post_is_refused(client: TestClient[Any, Any]) -> None:
    response = await client.post(
        "/api/sessions/abcd1234/allow", json={"destinations": ["x.com"]}, headers={"Origin": "http://evil.example"}
    )
    assert response.status == 403


async def test_index_embeds_the_sessions(client: TestClient[Any, Any], access_log: None) -> None:
    response = await client.get("/")
    assert response.status == 200
    html = await response.text()
    match = re.search(r'<script id="bootstrap" type="application/json">(.*?)</script>', html, re.DOTALL)
    assert match
    data = json.loads(match.group(1))
    assert [s["id"] for s in data["sessions"]] == ["abcd1234"]
    assert data["selected"]["session"]["id"] == "abcd1234"
    assert [d["host"] for d in data["selected"]["blocked"]] == ["github.com", "pypi.org"]


async def test_session_page_for_unknown_session_still_renders(client: TestClient[Any, Any]) -> None:
    response = await client.get("/s/nope")
    assert response.status == 200
    assert '"selected": null' in await response.text()


async def test_bootstrap_json_cannot_close_the_script_tag(
    client: TestClient[Any, Any], live_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = "1793872474.321 0 10.89.0.3 TCP_DENIED/403 0 GET http://a.com/</script><b> - HIER_NONE/- -\n"
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: log)
    html = await (await client.get("/")).text()
    assert "</script><b>" not in html


async def test_api_lists_sessions(client: TestClient[Any, Any]) -> None:
    data = await (await client.get("/api/sessions")).json()
    assert data["sessions"][0]["id"] == "abcd1234"


async def test_api_session_detail(client: TestClient[Any, Any], access_log: None, live_session: Session) -> None:
    live_session.allowlist.add(["github.com"])
    data = await (await client.get("/api/sessions/abcd1234")).json()
    assert data["session"]["allowed"] == ["github.com"]
    [blocked] = data["blocked"]
    assert blocked["host"] == "pypi.org"
    assert blocked["port"] == 443
    assert blocked["destination"] == "pypi.org"
    assert blocked["count"] == 1
    assert data["blocked_error"] is None


async def test_api_session_detail_reports_log_errors(
    client: TestClient[Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(self: ComposeProject) -> str:
        raise EngineError("proxy is gone")

    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", fail)
    data = await (await client.get("/api/sessions/abcd1234")).json()
    assert data["blocked"] == []
    assert data["blocked_error"] == "proxy is gone"


async def test_api_unknown_session(client: TestClient[Any, Any]) -> None:
    assert (await client.get("/api/sessions/nope")).status == 404


async def test_api_allow_and_revoke(
    client: TestClient[Any, Any], live_session: Session, reloads: list[str], host_resolver: dict[str, list[str]]
) -> None:
    response = await client.post("/api/sessions/abcd1234/allow", json={"destinations": ["pypi.org"]})
    assert response.status == 200
    assert await response.json() == {"changed": ["pypi.org"], "unchanged": [], "reload_error": None}
    assert live_session.allowlist.entries() == ["pypi.org"]
    response = await client.post("/api/sessions/abcd1234/revoke", json={"destinations": ["pypi.org"]})
    assert (await response.json())["changed"] == ["pypi.org"]
    assert live_session.allowlist.entries() == []
    assert reloads == [live_session.name, live_session.name]


async def test_api_allow_all(
    client: TestClient[Any, Any],
    live_session: Session,
    access_log: None,
    reloads: list[str],
    host_resolver: dict[str, list[str]],
) -> None:
    response = await client.post("/api/sessions/abcd1234/allow", json={"all": True})
    assert sorted((await response.json())["changed"]) == ["github.com", "pypi.org"]


async def test_api_allow_rejects_invalid(client: TestClient[Any, Any], reloads: list[str]) -> None:
    response = await client.post("/api/sessions/abcd1234/allow", json={"destinations": ["pypi.org:0"]})
    assert response.status == 400
    assert "Invalid destination" in (await response.json())["error"]
    response = await client.post("/api/sessions/abcd1234/allow", json={"destinations": "pypi.org"})
    assert response.status == 400


async def test_shell_websocket(
    client: TestClient[Any, Any], monkeypatch: pytest.MonkeyPatch, live_session: Session
) -> None:
    seen: list[str] = []

    def shell_command(self: ComposeProject, service: str) -> list[str]:
        seen.append(service)
        return ["sh", "-c", "read line; echo got:$line"]

    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.shell_command", shell_command)
    async with client.ws_connect("/api/sessions/abcd1234/shell?service=proxy&rows=24&cols=80") as ws:
        await ws.send_str(json.dumps({"type": "resize", "rows": 30, "cols": 90}))
        await ws.send_bytes(b"hi\n")
        output = b""
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                output += msg.data
            elif msg.type == WSMsgType.TEXT:
                assert json.loads(msg.data) == {"type": "exit", "code": 0}
    assert b"got:hi" in output
    assert seen == ["proxy"]


async def test_shell_rejects_unknown_service(client: TestClient[Any, Any]) -> None:
    response = await client.get("/api/sessions/abcd1234/shell?service=host")
    assert response.status == 400


def test_create_app_returns_application(registry: SessionRegistry) -> None:
    assert isinstance(create_app(registry, TOKEN), web.Application)


async def test_api_allow_all_keeps_ports_beyond_the_defaults(
    client: TestClient[Any, Any],
    live_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    reloads: list[str],
    host_resolver: dict[str, list[str]],
) -> None:
    log = "1793872477.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT db.internal:5432 - HIER_NONE/- text/html\n"
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: log)
    data = await (await client.get("/api/sessions/abcd1234")).json()
    assert data["blocked"][0]["destination"] == "db.internal:5432"
    response = await client.post("/api/sessions/abcd1234/allow", json={"all": True})
    assert (await response.json())["changed"] == ["db.internal:5432"]
