"""Exceptions to the proxy allowlist that can be added while a session runs.

The entries live in files in the session directory, which is mounted
read-only into the proxy. Destinations without a port go into two files
referenced by file ACLs in squid.conf; those with a port are kept in a list
and rendered into rules that squid.conf includes. Squid rereads all of them
on reconfigure.
"""

import logging
import os
import tempfile
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_sandbox.config import ConfigError
from agent_sandbox.destination import Destination
from agent_sandbox.squid import (
    DOMAINS_FILE,
    HOSTS_FILE,
    IPS_FILE,
    PORT_RULES_FILE,
    normalize_domains,
    render_port_rules,
)

log = logging.getLogger(__name__)

# The destinations with a port, in their canonical form
PORTS_FILE = "ports.txt"


def parse_destination(value: str) -> str:
    """Return the canonical form of a destination, or raise ConfigError.

    Squid dies on reconfigure if an ACL file holds an invalid entry, so
    everything is validated before it is written.
    """
    try:
        return str(Destination.parse(value))
    except ValueError as e:
        raise ConfigError(str(e)) from e


def _drop_covered(destinations: list[Destination]) -> list[Destination]:
    """Drop destinations with a port that a wildcard on the same port covers, like normalize_domains does."""
    kept = []
    for destination in destinations:
        same_port = [d.host for d in destinations if d.port == destination.port and not d.is_network]
        if destination.is_network or destination.host in normalize_domains([*same_port, destination.host]):
            kept.append(destination)
    return kept


@dataclass(frozen=True)
class DynamicAllowlist:
    """The dynamic exceptions of one session, stored in `directory`."""

    directory: Path

    def create(self) -> None:
        """Create the directory with empty lists, readable by Squid's unprivileged user."""
        self.directory.mkdir(mode=0o755)
        # mkdir's mode is subject to the umask
        self.directory.chmod(0o755)
        self._write(PORT_RULES_FILE, [])
        self._save([])
        self._write(HOSTS_FILE, [])

    def supports_ports(self) -> bool:
        """Return whether the session's squid.conf includes the rules for destinations with a port."""
        return (self.directory / PORT_RULES_FILE).is_file()

    def exists(self) -> bool:
        """Return whether the session has the directory, i.e. was started by a version supporting it."""
        return self.directory.is_dir()

    def domains(self) -> list[str]:
        """Return the allowed domains."""
        return self._read(DOMAINS_FILE)

    def networks(self) -> list[str]:
        """Return the allowed IP networks, single addresses as /32 or /128."""
        return self._read(IPS_FILE)

    def ported(self) -> list[str]:
        """Return the destinations limited to a port."""
        return self._read(PORTS_FILE)

    def entries(self) -> list[str]:
        """Return all entries: domains, networks, then those with a port."""
        return [*self.domains(), *self.networks(), *self.ported()]

    def destinations(self) -> list[Destination]:
        """Return all entries, parsed."""
        return [Destination.parse(entry) for entry in self.entries()]

    def allows(self, host: str, port: int | None, *, default_ports: Collection[int]) -> bool:
        """Return whether a request to `host` (a name or an IP address) on `port` matches an entry.

        Entries without a port cover `default_ports`.
        """
        return any(d.matches(host, port, default_ports=default_ports) for d in self.destinations())

    def add(self, values: Iterable[str]) -> list[str]:
        """Add destinations and return the ones that were not there yet.

        All values are validated first, so a typo leaves the lists unchanged.
        """
        current = self.entries()
        added = [e for e in dict.fromkeys(map(parse_destination, values)) if e not in current]
        self._save([*current, *added])
        return added

    def remove(self, values: Iterable[str]) -> list[str]:
        """Remove destinations and return the ones that were present."""
        current = self.entries()
        unwanted = {parse_destination(v) for v in values}
        removed = [e for e in current if e in unwanted]
        self._save([e for e in current if e not in unwanted])
        return removed

    def pins(self) -> dict[str, list[str]]:
        """Return the name -> addresses map that Squid reads via `hosts_file`."""
        pairs: dict[str, list[str]] = {}
        for line in self._read(HOSTS_FILE):
            ip, _, name = line.partition("\t")
            if name:
                pairs.setdefault(name, []).append(ip)
        return pairs

    def pin_hosts(self, mapping: Mapping[str, Iterable[str]]) -> None:
        """Pin names to IPv4/IPv6 addresses; existing names in `mapping` are replaced."""
        current = self.pins()
        for name, ips in mapping.items():
            current[name] = list(ips)
        self._write_hosts(current)

    def unpin_hosts(self, names: Iterable[str]) -> None:
        """Drop these names from the hosts file; unknown names are ignored."""
        current = self.pins()
        for name in names:
            current.pop(name, None)
        self._write_hosts(current)

    def _write_hosts(self, pairs: Mapping[str, Iterable[str]]) -> None:
        lines = [f"{ip}\t{name}" for name in sorted(pairs) for ip in pairs[name]]
        self._write(HOSTS_FILE, lines)

    def _save(self, entries: list[str]) -> None:
        destinations = [Destination.parse(e) for e in entries]
        portless = [d for d in destinations if d.port is None]
        ported = _drop_covered([d for d in destinations if d.port is not None])
        self._write(DOMAINS_FILE, normalize_domains(d.host for d in portless if not d.is_network))
        self._write(IPS_FILE, [d.host for d in portless if d.is_network])
        # Sessions started by older versions don't include the rules, see supports_ports
        if self.supports_ports():
            self._write(PORT_RULES_FILE, render_port_rules(ported, "dynamic"))
            self._write(PORTS_FILE, [str(d) for d in ported])

    def _read(self, name: str) -> list[str]:
        try:
            text = (self.directory / name).read_text()
        except FileNotFoundError:
            # Sessions started by older versions lack some or all files
            return []
        return [line for line in text.splitlines() if line]

    def _write(self, name: str, entries: list[str]) -> None:
        # Replace atomically, Squid may read the file at any time
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=f".{name}.")
        try:
            with os.fdopen(fd, "w") as f:
                f.writelines(f"{entry}\n" for entry in entries)
            Path(tmp).chmod(0o644)
            Path(tmp).replace(self.directory / name)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        log.debug("Wrote %d entries to %s", len(entries), self.directory / name)
