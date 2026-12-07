import stat
from pathlib import Path

import pytest

from agent_sandbox.allowlist import DynamicAllowlist, parse_destination
from agent_sandbox.config import ConfigError


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Example.COM", "example.com"),
        (".example.org", ".example.org"),
        ("10.1.2.3", "10.1.2.3/32"),
        ("10.0.0.0/8", "10.0.0.0/8"),
        ("fd00::1", "fd00::1/128"),
        ("db.internal:5432", "db.internal:5432"),
    ],
)
def test_parse_destination(value: str, expected: str) -> None:
    assert parse_destination(value) == expected


@pytest.mark.parametrize("value", ["", "exa mple.com", "example.com:0", "http://example.com", "10.1.2.3/8", "-a.com"])
def test_parse_destination_rejects_garbage(value: str) -> None:
    # A bad entry makes Squid die on reconfigure, so nothing unvalidated may reach the files
    with pytest.raises(ConfigError):
        parse_destination(value)


@pytest.fixture
def allowlist(tmp_path: Path) -> DynamicAllowlist:
    allowlist = DynamicAllowlist(tmp_path / "dynamic")
    allowlist.create()
    return allowlist


def test_create_makes_empty_files_readable_by_the_proxy_user(allowlist: DynamicAllowlist) -> None:
    assert allowlist.entries() == []
    for path in (allowlist.directory, *allowlist.directory.iterdir()):
        assert stat.S_IMODE(path.stat().st_mode) & 0o005 == (0o005 if path.is_dir() else 0o004)
    assert sorted(p.name for p in allowlist.directory.iterdir()) == [
        "domains.txt",
        "hosts",
        "ips.txt",
        "ports.conf",
        "ports.txt",
    ]


def test_add_splits_domains_and_ips(allowlist: DynamicAllowlist) -> None:
    added = allowlist.add(["pypi.org", "10.0.0.5", "pypi.org"])
    assert added == ["pypi.org", "10.0.0.5/32"]
    assert (allowlist.directory / "domains.txt").read_text() == "pypi.org\n"
    assert (allowlist.directory / "ips.txt").read_text() == "10.0.0.5/32\n"
    assert allowlist.add(["PyPI.org"]) == []
    assert allowlist.entries() == ["pypi.org", "10.0.0.5/32"]


def test_add_wildcard_drops_covered_domains(allowlist: DynamicAllowlist) -> None:
    # Squid refuses a dstdomain ACL holding both a domain and a covering wildcard
    allowlist.add(["files.example.com"])
    allowlist.add([".example.com"])
    assert allowlist.entries() == [".example.com"]


def test_add_is_all_or_nothing(allowlist: DynamicAllowlist) -> None:
    with pytest.raises(ConfigError):
        allowlist.add(["good.com", "bad domain"])
    assert allowlist.entries() == []


def test_remove(allowlist: DynamicAllowlist) -> None:
    allowlist.add(["a.com", "b.com", "192.168.0.0/16"])
    assert allowlist.remove(["a.com", "192.168.0.0/16", "c.com"]) == ["a.com", "192.168.0.0/16"]
    assert allowlist.entries() == ["b.com"]


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("pypi.org", True),
        ("files.pypi.org", False),
        ("example.com", True),
        ("www.example.com", True),
        ("notexample.com", False),
        ("10.1.2.3", True),
        ("10.2.0.1", False),
    ],
)
def test_allows(allowlist: DynamicAllowlist, host: str, allowed: bool) -> None:
    allowlist.add(["pypi.org", ".example.com", "10.1.0.0/16"])
    assert allowlist.allows(host, 443, default_ports=(80, 443)) is allowed


def test_allows_checks_ports(allowlist: DynamicAllowlist) -> None:
    allowlist.add(["pypi.org", "db.internal:5432"])
    assert not allowlist.allows("pypi.org", 5432, default_ports=(80, 443))
    assert allowlist.allows("db.internal", 5432, default_ports=(80, 443))
    assert not allowlist.allows("db.internal", 443, default_ports=(80, 443))


def test_add_with_port_writes_squid_rules(allowlist: DynamicAllowlist) -> None:
    added = allowlist.add(["db.internal:5432", "10.0.0.5:22", "pypi.org", "[fd00::1]:5432", ".corp.example:5432"])
    assert added == ["db.internal:5432", "10.0.0.5/32:22", "pypi.org", "[fd00::1/128]:5432", ".corp.example:5432"]
    # Ported entries stay out of the portless ACL files
    assert (allowlist.directory / "domains.txt").read_text() == "pypi.org\n"
    assert (allowlist.directory / "ips.txt").read_text() == ""
    assert (allowlist.directory / "ports.txt").read_text() == (
        "db.internal:5432\n10.0.0.5/32:22\n[fd00::1/128]:5432\n.corp.example:5432\n"
    )
    assert (allowlist.directory / "ports.conf").read_text().splitlines() == [
        "acl dynamic_port_22 port 22",
        "acl dynamic_ips_22 dst 10.0.0.5/32",
        "http_access allow dynamic_port_22 dynamic_ips_22",
        "acl dynamic_port_5432 port 5432",
        "acl dynamic_domains_5432 dstdomain db.internal .corp.example",
        "acl dynamic_ips_5432 dst fd00::1/128",
        "http_access allow dynamic_port_5432 dynamic_domains_5432",
        "http_access allow dynamic_port_5432 dynamic_ips_5432",
    ]
    assert allowlist.entries() == [
        "pypi.org",
        "db.internal:5432",
        "10.0.0.5/32:22",
        "[fd00::1/128]:5432",
        ".corp.example:5432",
    ]


def test_same_host_with_and_without_port_are_separate_entries(allowlist: DynamicAllowlist) -> None:
    assert allowlist.add(["db.internal", "db.internal:5432"]) == ["db.internal", "db.internal:5432"]
    assert allowlist.remove(["db.internal:5432"]) == ["db.internal:5432"]
    assert allowlist.entries() == ["db.internal"]
    assert (allowlist.directory / "ports.conf").read_text() == ""


def test_add_ported_wildcard_drops_covered_domains_on_that_port(allowlist: DynamicAllowlist) -> None:
    allowlist.add(["a.example.com:5432", "a.example.com:22"])
    allowlist.add([".example.com:5432"])
    assert allowlist.entries() == ["a.example.com:22", ".example.com:5432"]


def test_pin_hosts_writes_etc_hosts_format(allowlist: DynamicAllowlist) -> None:
    # Squid consumes this file via hosts_file, which is /etc/hosts format
    allowlist.pin_hosts({"pypi.org": ["151.101.0.223", "151.101.64.223"], "example.com": ["93.184.216.34"]})
    assert (allowlist.directory / "hosts").read_text() == (
        "93.184.216.34\texample.com\n151.101.0.223\tpypi.org\n151.101.64.223\tpypi.org\n"
    )
    assert allowlist.pins() == {"example.com": ["93.184.216.34"], "pypi.org": ["151.101.0.223", "151.101.64.223"]}


def test_pin_hosts_merges_with_existing(allowlist: DynamicAllowlist) -> None:
    allowlist.pin_hosts({"a.com": ["10.0.0.1"]})
    allowlist.pin_hosts({"b.com": ["10.0.0.2"]})
    assert allowlist.pins() == {"a.com": ["10.0.0.1"], "b.com": ["10.0.0.2"]}


def test_pin_hosts_replaces_addresses_for_the_same_name(allowlist: DynamicAllowlist) -> None:
    allowlist.pin_hosts({"a.com": ["10.0.0.1"]})
    allowlist.pin_hosts({"a.com": ["10.0.0.9"]})
    assert allowlist.pins() == {"a.com": ["10.0.0.9"]}


def test_unpin_hosts_drops_names(allowlist: DynamicAllowlist) -> None:
    allowlist.pin_hosts({"a.com": ["10.0.0.1"], "b.com": ["10.0.0.2"]})
    allowlist.unpin_hosts(["a.com", "missing.com"])
    assert allowlist.pins() == {"b.com": ["10.0.0.2"]}


def test_missing_files_read_as_empty(tmp_path: Path) -> None:
    # Sessions started by older versions lack some or all of the files
    allowlist = DynamicAllowlist(tmp_path / "dynamic")
    assert allowlist.entries() == []
    assert allowlist.pins() == {}
    assert not allowlist.exists()
    allowlist.directory.mkdir()
    assert allowlist.exists()
