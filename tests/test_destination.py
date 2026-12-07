import pytest

from agent_sandbox.destination import Destination


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Example.COM", "example.com"),
        (".example.org", ".example.org"),
        ("10.1.2.3", "10.1.2.3/32"),
        ("10.0.0.0/8", "10.0.0.0/8"),
        ("fd00::1", "fd00::1/128"),
        ("DB.internal:5432", "db.internal:5432"),
        (".example.org:8443", ".example.org:8443"),
        ("10.1.2.3:22", "10.1.2.3/32:22"),
        ("10.0.0.0/8:22", "10.0.0.0/8:22"),
        ("[fd00::1]:5432", "[fd00::1/128]:5432"),
        ("[fd00::/8]:5432", "[fd00::/8]:5432"),
        ("[10.1.2.3]:22", "10.1.2.3/32:22"),
    ],
)
def test_parse_normalizes(value: str, expected: str) -> None:
    assert str(Destination.parse(value)) == expected
    # The canonical form parses back to itself, so it can be stored and revoked
    assert Destination.parse(expected) == Destination.parse(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "exa mple.com",
        "http://example.com",
        "10.1.2.3/8",
        "-a.com",
        "example.com:",
        "example.com:0",
        "example.com:65536",
        "example.com:http",
        "example.com:+80",
        ":80",
        "[example.com]:80",
        "[fd00::1]",
        "[fd00::1]:",
        "fd00::1:99999x",
    ],
)
def test_parse_rejects_garbage(value: str) -> None:
    with pytest.raises(ValueError, match="Invalid destination"):
        Destination.parse(value)


def test_parse_ipv6_without_brackets_has_no_port() -> None:
    # Unbracketed, the last group is part of the address, not a port
    destination = Destination.parse("fd00::1:22")
    assert destination.port is None
    assert str(destination) == "fd00::1:22/128"


@pytest.mark.parametrize(
    ("entry", "host", "port", "matches"),
    [
        ("pypi.org", "pypi.org", 443, True),
        ("pypi.org", "pypi.org", 80, True),
        ("pypi.org", "pypi.org", None, True),
        ("pypi.org", "pypi.org", 8080, True),
        ("pypi.org", "pypi.org", 5432, False),
        ("pypi.org", "files.pypi.org", 443, False),
        (".example.com", "example.com", 443, True),
        (".example.com", "www.example.com", 443, True),
        (".example.com", "notexample.com", 443, False),
        ("10.1.0.0/16", "10.1.2.3", 443, True),
        ("10.1.0.0/16", "10.2.0.1", 443, False),
        ("db.internal:5432", "db.internal", 5432, True),
        ("db.internal:5432", "DB.internal", 5432, True),
        ("db.internal:5432", "db.internal", 443, False),
        ("db.internal:5432", "db.internal", None, False),
        ("10.0.0.0/8:22", "10.9.9.9", 22, True),
        ("10.0.0.0/8:22", "db.internal", 22, False),
    ],
)
def test_matches(entry: str, host: str, port: int | None, matches: bool) -> None:
    # Entries without a port cover the ports every allowed destination gets
    assert Destination.parse(entry).matches(host, port, default_ports=(80, 443, 8080)) is matches


@pytest.mark.parametrize(
    ("host", "port", "expected"),
    [
        ("pypi.org", 443, "pypi.org"),
        ("pypi.org", None, "pypi.org"),
        ("db.internal", 5432, "db.internal:5432"),
        ("10.0.0.5", 22, "10.0.0.5/32:22"),
        ("fd00::1", 22, "[fd00::1/128]:22"),
        ("fd00::1", 443, "fd00::1/128"),
    ],
)
def test_for_request_adds_port_only_when_needed(host: str, port: int | None, expected: str) -> None:
    assert str(Destination.for_request(host, port, default_ports=(80, 443))) == expected
