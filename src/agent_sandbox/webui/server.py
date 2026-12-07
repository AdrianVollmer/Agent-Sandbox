"""A small web server to watch and manage running sessions from the browser.

Anyone who can talk to it can open the sandbox's firewall and get a shell in
the containers, so every request except for static files needs the secret
token. The token travels in the URL once and is then kept in a strict
same-site cookie. Requests naming a foreign Host (DNS rebinding) or coming
from a foreign Origin (cross-site requests) are refused on top of that.
"""

import asyncio
import contextlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable, Collection
from importlib import resources
from typing import Any

from aiohttp import WSMsgType, web

from agent_sandbox.accesslog import Denial
from agent_sandbox.compose import AGENT_SERVICE, PROXY_SERVICE
from agent_sandbox.config import ConfigError
from agent_sandbox.control import blocked_destinations, change_allowlist, denial_destination, describe_session
from agent_sandbox.engine import EngineError
from agent_sandbox.session import Session, SessionRegistry
from agent_sandbox.webui.terminal import PtyProcess

log = logging.getLogger(__name__)

COOKIE = "agent_sandbox_token"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SHELL_SERVICES = (AGENT_SERVICE, PROXY_SERVICE)

_REGISTRY: web.AppKey[SessionRegistry] = web.AppKey("registry", SessionRegistry)
_TOKEN: web.AppKey[str] = web.AppKey("token", str)
_HOSTS: web.AppKey[frozenset[str] | None] = web.AppKey("hosts", frozenset)
_PACKAGE = resources.files("agent_sandbox.webui")

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def create_app(
    registry: SessionRegistry, token: str, *, hosts: Collection[str] | None = LOOPBACK_HOSTS
) -> web.Application:
    """Return the web application.

    `hosts` are the host names the browser may use to reach us; None
    accepts any, for when listening on all interfaces.
    """
    app = web.Application(middlewares=[_guard])
    app[_REGISTRY] = registry
    app[_TOKEN] = token
    app[_HOSTS] = None if hosts is None else frozenset(hosts)
    app.router.add_get("/", _index)
    app.router.add_get("/s/{id}", _index)
    app.router.add_get("/api/sessions", _api_sessions)
    app.router.add_get("/api/sessions/{id}", _api_session)
    app.router.add_post("/api/sessions/{id}/allow", _api_allow)
    app.router.add_post("/api/sessions/{id}/revoke", _api_revoke)
    app.router.add_get("/api/sessions/{id}/shell", _shell)
    app.router.add_static("/static", str(_PACKAGE / "static"))
    return app


def _refuse(request: web.Request, status: int, message: str) -> web.Response:
    log.warning("Refused %s %s: %s", request.method, request.path, message)
    if request.path.startswith("/api/"):
        return web.json_response({"error": message}, status=status)
    return web.Response(text=message + "\n", status=status)


def _host_name(host: str) -> str:
    """Return the name part of a Host header, also for bracketed IPv6 addresses."""
    if host.startswith("["):
        return host[1 : host.find("]")]
    return host.rpartition(":")[0] if host.count(":") == 1 else host


@web.middleware
async def _guard(request: web.Request, handler: Handler) -> web.StreamResponse:
    hosts = request.app[_HOSTS]
    if hosts is not None and _host_name(request.host) not in hosts:
        return _refuse(request, 403, f"Unexpected Host {request.host!r}")
    origin = request.headers.get("Origin")
    if origin is not None and origin != f"{request.scheme}://{request.host}":
        return _refuse(request, 403, f"Cross-origin request from {origin!r}")
    if request.path.startswith("/static/"):
        return await handler(request)
    token = request.app[_TOKEN]
    if request.path == "/" and "token" in request.query:
        if not secrets.compare_digest(request.query["token"], token):
            return _refuse(request, 401, "Wrong token. Open the URL printed by `agent-sandbox webui`.")
        response = web.HTTPSeeOther("/")
        response.set_cookie(COOKIE, token, httponly=True, samesite="Strict", path="/")
        raise response
    if not secrets.compare_digest(request.cookies.get(COOKIE, ""), token):
        return _refuse(request, 401, "Not signed in. Open the URL printed by `agent-sandbox webui`.")
    return await handler(request)


def _find(request: web.Request) -> Session | None:
    wanted = request.match_info["id"]
    return next((s for s in request.app[_REGISTRY].sessions() if s.short_id == wanted), None)


def _session(request: web.Request) -> Session:
    if session := _find(request):
        return session
    raise web.HTTPNotFound(
        text=json.dumps({"error": f"No running session {request.match_info['id']!r}"}), content_type="application/json"
    )


def _denial(session: Session, denial: Denial) -> dict[str, Any]:
    return {
        "host": denial.host,
        "port": denial.port,
        # What the Allow button sends
        "destination": denial_destination(session, denial),
        "count": denial.count,
        "last_seen": denial.last_seen.isoformat(),
    }


async def _detail(session: Session) -> dict[str, Any]:
    """Return what the UI shows about one session."""
    try:
        blocked = [_denial(session, d) for d in await asyncio.to_thread(blocked_destinations, session)]
        error = None
    except EngineError as e:
        blocked, error = [], str(e)
    return {"session": describe_session(session), "blocked": blocked, "blocked_error": error}


async def _index(request: web.Request) -> web.Response:
    registry = request.app[_REGISTRY]
    sessions = await asyncio.to_thread(registry.sessions)
    wanted = request.match_info.get("id")
    selected = next((s for s in sessions if s.short_id == wanted), None) if wanted else next(iter(sessions), None)
    bootstrap = {
        "sessions": [describe_session(s) for s in sessions],
        "selected": await _detail(selected) if selected else None,
    }
    # < keeps any "</script>" in the data from ending the script element
    payload = json.dumps(bootstrap).replace("<", "\\u003c")
    html = (_PACKAGE / "index.html").read_text().replace("__BOOTSTRAP__", payload)
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})


async def _api_sessions(request: web.Request) -> web.Response:
    sessions = await asyncio.to_thread(request.app[_REGISTRY].sessions)
    return web.json_response({"sessions": [describe_session(s) for s in sessions]})


async def _api_session(request: web.Request) -> web.Response:
    return web.json_response(await _detail(_session(request)))


async def _destinations(request: web.Request, session: Session) -> list[str]:
    try:
        body = await request.json()
    except ValueError as e:
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "Expected a JSON body"}), content_type="application/json"
        ) from e
    if isinstance(body, dict) and body.get("all") is True:
        denials = await asyncio.to_thread(blocked_destinations, session)
        # dict.fromkeys dedupes while preserving newest-first order
        return list(dict.fromkeys(denial_destination(session, d) for d in denials))
    destinations = body.get("destinations") if isinstance(body, dict) else None
    if not isinstance(destinations, list) or not all(isinstance(d, str) for d in destinations):
        raise web.HTTPBadRequest(
            text=json.dumps({"error": "Expected {destinations: [...]}"}), content_type="application/json"
        )
    return destinations


async def _change(request: web.Request, *, add: bool) -> web.Response:
    session = _session(request)
    try:
        destinations = await _destinations(request, session)
        change = await asyncio.to_thread(change_allowlist, session, destinations, add=add)
    except ConfigError as e:
        return web.json_response({"error": str(e)}, status=400)
    except EngineError as e:
        return web.json_response({"error": str(e)}, status=502)
    return web.json_response(
        {"changed": change.changed, "unchanged": change.unchanged, "reload_error": change.reload_error}
    )


async def _api_allow(request: web.Request) -> web.Response:
    return await _change(request, add=True)


async def _api_revoke(request: web.Request) -> web.Response:
    return await _change(request, add=False)


def _dimension(request: web.Request, name: str, default: int) -> int:
    try:
        return min(max(int(request.query.get(name, default)), 1), 1000)
    except ValueError:
        return default


async def _shell(request: web.Request) -> web.StreamResponse:
    session = _session(request)
    service = request.query.get("service", AGENT_SERVICE)
    if service not in SHELL_SERVICES:
        return _refuse(request, 400, f"Unknown service {service!r}, expected one of {', '.join(SHELL_SERVICES)}")
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    argv = session.project.shell_command(service)
    try:
        pty = await PtyProcess.spawn(argv, rows=_dimension(request, "rows", 24), cols=_dimension(request, "cols", 80))
    except OSError as e:
        log.warning("Cannot start a shell in %s of %s: %s", service, session.short_id, e)
        await ws.send_str(json.dumps({"type": "error", "message": str(e)}))
        await ws.close()
        return ws
    log.info("Opened a shell in %s of session %s", service, session.short_id)
    pump = asyncio.create_task(_pump(pty, ws))
    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                pty.write(msg.data)
            elif msg.type == WSMsgType.TEXT:
                _control(pty, msg.data)
    finally:
        pump.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pump
        await pty.close()
        log.info("Closed the shell in %s of session %s", service, session.short_id)
    return ws


async def _pump(pty: PtyProcess, ws: web.WebSocketResponse) -> None:
    """Forward the terminal's output until it closes, then report the exit code."""
    while chunk := await pty.read():
        await ws.send_bytes(chunk)
    code = await pty.wait()
    await ws.send_str(json.dumps({"type": "exit", "code": code}))
    await ws.close()


def _control(pty: PtyProcess, text: str) -> None:
    """Handle a control message from the browser; only resizing exists."""
    try:
        message = json.loads(text)
        if message.get("type") == "resize":
            pty.resize(rows=int(message["rows"]), cols=int(message["cols"]))
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        log.debug("Ignoring malformed control message %r: %s", text, e)


def serve(registry: SessionRegistry, *, host: str, port: int, announce: Callable[[str], None]) -> None:
    """Run the web UI until interrupted, passing the sign-in URL to `announce` first."""
    token = secrets.token_urlsafe(32)
    wildcard = host in ("", "0.0.0.0", "::")  # noqa: S104 - recognizing, not binding
    if host not in LOOPBACK_HOSTS:
        log.warning("Listening on %s: anyone with the URL can change the allowlist and open shells", host or "*")
    app = create_app(registry, token, hosts=None if wildcard else LOOPBACK_HOSTS | {host})
    shown = "127.0.0.1" if wildcard else (f"[{host}]" if ":" in host else host)
    announce(f"http://{shown}:{port}/?token={token}")
    # Our own logging reports what matters, aiohttp's access log is noise at this level
    web.run_app(app, host=host or None, port=port, print=None, access_log=None)
