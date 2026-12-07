"""Destinations the proxy lets through: a domain, IP address or network, optionally limited to one port."""

import ipaddress
import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import Self

_DOMAIN_RE = re.compile(r"^\.?([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)*[a-z0-9]([a-z0-9-]*[a-z0-9])?$", re.IGNORECASE)
# IPv6 addresses need brackets to carry a port, like in URLs
_BRACKETED_RE = re.compile(r"^\[(?P<host>[^\]]+)\]:(?P<port>[^:]*)$")
_PORT_RE = re.compile(r"^[0-9]{1,5}$")
# The ports every allowed destination gets, before proxy.allowed_ports
WEB_PORTS = (80, 443)


def is_valid_domain(domain: str) -> bool:
    """Return whether `domain` is a host name, optionally with a leading dot for subdomains."""
    return bool(_DOMAIN_RE.match(domain))


def parse_network(value: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    """Parse an IP address or network, raising ValueError for invalid ones.

    Strict, since host bits set in a network (10.1.2.3/8) are most likely a typo.
    """
    return ipaddress.ip_network(value, strict=True)


def _invalid(value: str) -> ValueError:
    return ValueError(
        f"Invalid destination {value!r}, expected a domain (.example.com for subdomains), IP or network, "
        "optionally with :port ([...]:port for IPv6)"
    )


@dataclass(frozen=True)
class Destination:
    """A normalized destination.

    `host` is a lowercase domain (leading dot for subdomains) or a network in
    CIDR notation. Without a port, the destination is reachable on the ports
    every allowed destination gets.
    """

    host: str
    port: int | None = None

    @classmethod
    def parse(cls, value: str) -> Self:
        """Parse `host`, `host:port` or `[ipv6]:port`, raising ValueError for anything else.

        Squid dies on reconfigure if an ACL holds an invalid entry, so this is strict.
        """
        host, port = value, None
        if match := _BRACKETED_RE.match(value):
            host, port = match["host"], cls._parse_port(value, match["port"])
            if not cls._is_network(host):
                raise _invalid(value)
        elif value.count(":") == 1:
            host, _, port_text = value.partition(":")
            port = cls._parse_port(value, port_text)
        try:
            return cls(str(parse_network(host)), port)
        except ValueError:
            pass
        if is_valid_domain(host):
            return cls(host.lower(), port)
        raise _invalid(value)

    @classmethod
    def for_request(cls, host: str, port: int | None, *, default_ports: Collection[int]) -> Self:
        """Return what to allow so a request to `host` on `port` goes through.

        Raises ValueError if `host` is not a valid destination.
        """
        # IPv6 addresses have at least two colons, so they never parse as host:port
        destination = cls.parse(host)
        if port is None or port in default_ports:
            return destination
        return cls(destination.host, port)

    @staticmethod
    def _parse_port(value: str, text: str) -> int:
        if not _PORT_RE.match(text) or not 1 <= int(text) <= 65535:
            raise _invalid(value)
        return int(text)

    @staticmethod
    def _is_network(host: str) -> bool:
        try:
            parse_network(host)
        except ValueError:
            return False
        return True

    @property
    def is_network(self) -> bool:
        """Return whether this is an IP address or network rather than a name."""
        return "/" in self.host

    @property
    def is_wildcard(self) -> bool:
        """Return whether this includes all subdomains."""
        return self.host.startswith(".")

    def matches(self, host: str, port: int | None, *, default_ports: Collection[int]) -> bool:
        """Return whether a request to `host` (a name or an IP address) on `port` is covered.

        `port` None means unknown, which only portless destinations cover.
        """
        if self.port is None:
            if port is not None and port not in default_ports:
                return False
        elif port != self.port:
            return False
        host = host.lower()
        if self.is_network:
            try:
                return ipaddress.ip_address(host) in ipaddress.ip_network(self.host)
            except ValueError:
                return False
        if self.is_wildcard:
            return host == self.host[1:] or host.endswith(self.host)
        return host == self.host

    def __str__(self) -> str:
        """Return the canonical form, which parses back to an equal destination."""
        if self.port is None:
            return self.host
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"
