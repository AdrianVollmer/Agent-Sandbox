"""Operations on running sessions, shared by the command line and the web UI."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from agent_sandbox.accesslog import Denial, denied_destinations
from agent_sandbox.allowlist import parse_destination
from agent_sandbox.config import ConfigError
from agent_sandbox.destination import Destination
from agent_sandbox.engine import EngineError
from agent_sandbox.hostdns import resolve_on_host
from agent_sandbox.session import Session

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AllowlistChange:
    """The outcome of allowing or revoking destinations.

    `reload_error` is set when the files were changed but the proxy could
    not be told; the change then applies on the next successful reload.
    """

    changed: list[str]
    unchanged: list[str]
    reload_error: str | None = None


def describe_session(session: Session) -> dict[str, Any]:
    """Return a session and its exceptions as a JSON-friendly dict."""
    return {
        "id": session.short_id,
        "name": session.name,
        "engine": session.engine,
        "cwd": str(session.cwd),
        "started": session.started.isoformat(),
        "allowed": session.allowlist.entries(),
    }


def blocked_destinations(session: Session) -> list[Denial]:
    """Return what the proxy denied, newest first, leaving out what was allowed since.

    Raises EngineError if the access log cannot be read.
    """
    allowlist = session.allowlist
    log_text = session.project.proxy_access_log()
    return [
        d
        for d in denied_destinations(log_text.splitlines())
        if not allowlist.allows(d.host, d.port, default_ports=session.default_ports)
    ]


def denial_destination(session: Session, denial: Denial) -> str:
    """Return what to allow so the denied requests go through: the host, plus the port if it is not a default one."""
    try:
        return str(Destination.for_request(denial.host, denial.port, default_ports=session.default_ports))
    except ValueError:
        # Let change_allowlist report it like any other invalid destination
        return denial.host


def _pinnable(entries: Iterable[str]) -> set[str]:
    """Return the names in `entries` that can be resolved and pinned: not a wildcard, not a network."""
    destinations = map(Destination.parse, entries)
    return {d.host for d in destinations if not d.is_network and not d.is_wildcard}


def change_allowlist(session: Session, destinations: Iterable[str], *, add: bool) -> AllowlistChange:
    """Allow or revoke `destinations` for a running session and reload its proxy.

    Raises ConfigError for an invalid destination or a session that cannot
    change its allowlist, before anything changes.
    """
    allowlist = session.allowlist
    if not allowlist.exists():
        msg = f"Session {session.short_id} was started by an older version and cannot be changed at runtime"
        raise ConfigError(msg)
    requested = list(dict.fromkeys(map(parse_destination, destinations)))
    if add and not allowlist.supports_ports() and (ported := [e for e in requested if Destination.parse(e).port]):
        msg = (
            f"Session {session.short_id} was started by an older version and cannot allow single ports "
            f"({', '.join(ported)}), restart it or allow the destinations without a port"
        )
        raise ConfigError(msg)
    changed = allowlist.add(requested) if add else allowlist.remove(requested)
    unchanged = [e for e in requested if e not in changed]
    if add and (names := _pinnable(changed)):
        allowlist.pin_hosts(resolve_on_host(sorted(names)))
    elif not add and (names := _pinnable(changed) - _pinnable(allowlist.entries())):
        # Names still allowed on another port stay pinned
        allowlist.unpin_hosts(names)
    if not changed:
        return AllowlistChange(changed, unchanged)
    log.info("%s %s for session %s", "Allowed" if add else "Revoked", ", ".join(changed), session.short_id)
    try:
        session.project.reload_proxy()
    except EngineError as e:
        log.warning("Reloading the proxy of %s failed: %s", session.short_id, e)
        return AllowlistChange(changed, unchanged, reload_error=str(e))
    return AllowlistChange(changed, unchanged)
