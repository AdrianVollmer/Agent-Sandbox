import os
import socket
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from agent_sandbox.session import Session, SessionRegistry

MINIMAL_CONFIG = """
[agent]
image = "localhost/agent:latest"

[proxy]
allowed_domains = [".anthropic.com"]
"""


@pytest.fixture
def write_config(tmp_path: Path) -> Callable[[str], Path]:
    def _write(content: str = MINIMAL_CONFIG) -> Path:
        path = tmp_path / "config.toml"
        path.write_text(content)
        return path

    return _write


@pytest.fixture
def live_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    session = Session(
        name="agent-sandbox-abcd1234",
        engine="podman",
        directory=tmp_path / "work",
        cwd=tmp_path,
        pid=os.getpid(),
        started=datetime(2026, 11, 5, 10, 0, tzinfo=UTC),
    )
    session.directory.mkdir()
    session.allowlist.create()
    SessionRegistry(tmp_path / "state" / "agent-sandbox" / "sessions").register(session)
    return session


@pytest.fixture
def reloads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.reload_proxy", lambda self: calls.append(self.name))
    return calls


@pytest.fixture
def host_resolver(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    table: dict[str, list[str]] = {}

    def resolve(host: str, *_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in table[host]]

    monkeypatch.setattr("agent_sandbox.hostdns.socket.getaddrinfo", resolve)
    return table
