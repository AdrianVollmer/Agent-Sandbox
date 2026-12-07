import shutil

import pytest

from agent_sandbox.config import ConfigError
from agent_sandbox.control import blocked_destinations, change_allowlist, denial_destination, describe_session
from agent_sandbox.engine import ComposeProject, EngineError
from agent_sandbox.session import Session

ACCESS_LOG = """\
1793872474.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT pypi.org:443 - HIER_NONE/- text/html
1793872476.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT github.com:443 - HIER_NONE/- text/html
1793872477.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT db.internal:5432 - HIER_NONE/- text/html
"""


@pytest.fixture
def access_log(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: ACCESS_LOG)


def test_blocked_destinations_leaves_out_allowed(live_session: Session, access_log: None) -> None:
    live_session.allowlist.add(["github.com", "db.internal"])
    # db.internal is allowed, but not on port 5432
    assert [d.host for d in blocked_destinations(live_session)] == ["db.internal", "pypi.org"]
    live_session.allowlist.add(["db.internal:5432"])
    assert [d.host for d in blocked_destinations(live_session)] == ["pypi.org"]


def test_denial_destination_carries_port_only_when_needed(live_session: Session, access_log: None) -> None:
    assert [denial_destination(live_session, d) for d in blocked_destinations(live_session)] == [
        "db.internal:5432",
        "github.com",
        "pypi.org",
    ]


def test_change_allowlist_pins_ported_names(
    live_session: Session, reloads: list[str], host_resolver: dict[str, list[str]]
) -> None:
    host_resolver["db.internal"] = ["10.0.0.5"]
    change_allowlist(live_session, ["db.internal:5432", "db.internal"], add=True)
    assert live_session.allowlist.pins() == {"db.internal": ["10.0.0.5"]}
    # Still needed for db.internal
    change_allowlist(live_session, ["db.internal:5432"], add=False)
    assert live_session.allowlist.pins() == {"db.internal": ["10.0.0.5"]}
    change_allowlist(live_session, ["db.internal"], add=False)
    assert live_session.allowlist.pins() == {}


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
        change_allowlist(live_session, ["pypi.org:0"], add=True)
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


def test_change_allowlist_refuses_ports_for_sessions_without_port_rules(
    live_session: Session, reloads: list[str]
) -> None:
    # Sessions started by older versions don't include the rules file in squid.conf
    (live_session.allowlist.directory / "ports.conf").unlink()
    with pytest.raises(ConfigError, match="restart"):
        change_allowlist(live_session, ["db.internal:5432"], add=True)
    assert live_session.allowlist.entries() == []
    change_allowlist(live_session, ["db.internal"], add=True)
    assert live_session.allowlist.entries() == ["db.internal"]
    # Saving portless entries must not make the session look like it supports ports
    with pytest.raises(ConfigError, match="restart"):
        change_allowlist(live_session, ["db.internal:5432"], add=True)
