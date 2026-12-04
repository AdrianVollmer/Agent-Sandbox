import shutil

import pytest

from agent_sandbox.config import ConfigError
from agent_sandbox.control import blocked_destinations, change_allowlist, describe_session
from agent_sandbox.engine import ComposeProject, EngineError
from agent_sandbox.session import Session

ACCESS_LOG = """\
1793872474.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT pypi.org:443 - HIER_NONE/- text/html
1793872476.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT github.com:443 - HIER_NONE/- text/html
"""


@pytest.fixture
def access_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: ACCESS_LOG)


def test_blocked_destinations_leaves_out_allowed(live_session: Session, access_log: None) -> None:
    live_session.allowlist.add(["github.com"])
    assert [d.host for d in blocked_destinations(live_session)] == ["pypi.org"]


def test_change_allowlist_adds_pins_and_reloads(
    live_session: Session, reloads: list[str], host_resolver: dict[str, list[str]]
) -> None:
    host_resolver["pypi.org"] = ["151.101.0.223"]
    change = change_allowlist(live_session, ["pypi.org", ".wild.com"], add=True)
    assert change.changed == ["pypi.org", ".wild.com"]
    assert change.unchanged == []
    assert change.reload_error is None
    assert live_session.allowlist.pins() == {"pypi.org": ["151.101.0.223"]}
    assert reloads == [live_session.name]


def test_change_allowlist_reports_unchanged_and_skips_reload(live_session: Session, reloads: list[str]) -> None:
    live_session.allowlist.add(["pypi.org"])
    change = change_allowlist(live_session, ["pypi.org"], add=True)
    assert change.changed == []
    assert change.unchanged == ["pypi.org"]
    assert reloads == []


def test_change_allowlist_rejects_invalid_destination(live_session: Session, reloads: list[str]) -> None:
    with pytest.raises(ConfigError, match="Invalid destination"):
        change_allowlist(live_session, ["pypi.org:443"], add=True)
    assert reloads == []


def test_change_allowlist_keeps_change_when_reload_fails(
    live_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(self: ComposeProject) -> None:
        raise EngineError("boom")

    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.reload_proxy", fail)
    change = change_allowlist(live_session, ["pypi.org"], add=True)
    assert change.changed == ["pypi.org"]
    assert change.reload_error == "boom"
    assert live_session.allowlist.entries() == ["pypi.org"]


def test_revoke_unpins(live_session: Session, reloads: list[str], host_resolver: dict[str, list[str]]) -> None:
    host_resolver["pypi.org"] = ["151.101.0.223"]
    change_allowlist(live_session, ["pypi.org"], add=True)
    change = change_allowlist(live_session, ["pypi.org", "nothere.com"], add=False)
    assert change.changed == ["pypi.org"]
    assert change.unchanged == ["nothere.com"]
    assert live_session.allowlist.pins() == {}


def test_describe_session(live_session: Session) -> None:
    live_session.allowlist.add(["pypi.org"])
    assert describe_session(live_session) == {
        "id": "abcd1234",
        "name": live_session.name,
        "engine": "podman",
        "cwd": str(live_session.cwd),
        "started": live_session.started.isoformat(),
        "allowed": ["pypi.org"],
    }


def test_change_allowlist_refuses_sessions_without_runtime_exceptions(
    live_session: Session, reloads: list[str]
) -> None:
    shutil.rmtree(live_session.allowlist.directory)
    with pytest.raises(ConfigError, match="older version"):
        change_allowlist(live_session, ["pypi.org"], add=True)
    assert reloads == []
