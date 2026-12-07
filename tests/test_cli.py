import json
import sys
import tempfile
from collections.abc import Callable
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any

import pytest
from click.shell_completion import CompletionItem, ShellComplete
from click.testing import CliRunner

from agent_sandbox.cli import cli
from agent_sandbox.engine import ComposeProject, EngineError
from agent_sandbox.session import Session, SessionRegistry
from tests.conftest import MINIMAL_CONFIG


def test_render_prints_compose_and_squid_conf(write_config: Callable[..., Path]) -> None:
    result = CliRunner().invoke(cli, ["render", "--config", str(write_config())])
    assert result.exit_code == 0, result.output
    compose_text, squid_text = result.output.split("# squid.conf\n")
    compose = json.loads(compose_text.removeprefix("# compose.yaml\n"))
    assert compose["services"]["agent"]["image"] == "localhost/agent:latest"
    assert "acl allowed_domains dstdomain .anthropic.com" in squid_text


def test_invalid_config_reports_error(write_config: Callable[..., Path]) -> None:
    result = CliRunner().invoke(cli, ["render", "--config", str(write_config("[agent]"))])
    assert result.exit_code == 2
    assert "agent: set exactly one of" in result.output


@pytest.fixture
def fake_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def _run(self: ComposeProject, *, run_args: tuple[str, ...], command: tuple[str, ...]) -> int:
        seen["command"] = command
        seen["compose"] = json.loads(self.file.read_text())
        return 3

    def _teardown(self: ComposeProject, *, log_file: Path, cleanup: Path) -> None:
        seen["teardown"] = {
            "log_file": log_file,
            "cleanup": cleanup,
            "files": sorted(p.name for p in cleanup.iterdir()),
        }

    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.run", _run)
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.teardown_detached", _teardown)
    monkeypatch.setattr("agent_sandbox.engine.shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return seen


SHELL_CONFIG = MINIMAL_CONFIG.replace('image = "localhost/agent:latest"', 'image = "i"\ncommand = ["bash"]')


def test_run_passes_exit_code_and_compose(write_config: Callable[..., Path], fake_run: dict[str, Any]) -> None:
    result = CliRunner().invoke(cli, ["run", "--config", str(write_config())])
    assert result.exit_code == 3, result.output
    assert "agent" in fake_run["compose"]["services"]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ([], ("bash",)),
        (["claude", "--dangerously-skip-permissions"], ("claude", "--dangerously-skip-permissions")),
        # Once the command starts, our own options are not parsed any more
        (["claude", "-c", "--engine", "x"], ("claude", "-c", "--engine", "x")),
        (["--", "claude"], ("claude",)),
    ],
)
def test_run_command_line(
    write_config: Callable[..., Path], fake_run: dict[str, Any], args: list[str], expected: tuple[str, ...]
) -> None:
    result = CliRunner().invoke(cli, ["run", "--config", str(write_config(SHELL_CONFIG)), *args])
    assert result.exit_code == 3, result.output
    assert fake_run["command"] == expected


def test_run_without_command_uses_image_default(write_config: Callable[..., Path], fake_run: dict[str, Any]) -> None:
    result = CliRunner().invoke(cli, ["run", "--config", str(write_config())])
    assert result.exit_code == 3, result.output
    assert fake_run["command"] == ()


def test_presets_command_lists_presets() -> None:
    result = CliRunner().invoke(cli, ["presets"])
    assert result.exit_code == 0
    assert "debian" in result.output
    assert "deb.debian.org" in result.output


@pytest.mark.parametrize("rebuild", [False, True])
def test_run_builds_inline_dockerfile(
    write_config: Callable[..., Path], fake_run: dict[str, Any], monkeypatch: pytest.MonkeyPatch, rebuild: bool
) -> None:
    builds: list[tuple[str, str, bool]] = []

    def fake_ensure(engine: str, tag: str, dockerfile: str, *, context: Path, rebuild: bool = False) -> None:
        builds.append((tag, dockerfile, rebuild))
        assert context.is_dir()
        # The build context must not contain the compose file, which may hold secrets
        assert list(context.iterdir()) == []

    monkeypatch.setattr("agent_sandbox.engine.ensure_image", fake_ensure)
    config = write_config('[agent]\nbuild = "FROM debian"\n[proxy]\npresets = ["debian"]')
    result = CliRunner().invoke(cli, ["run", "--config", str(config), *(["--rebuild"] if rebuild else [])])
    assert result.exit_code == 3, result.output
    [(tag, dockerfile, seen_rebuild)] = builds
    assert dockerfile == "FROM debian"
    assert seen_rebuild is rebuild
    assert fake_run["compose"]["services"]["agent"]["image"] == tag


def test_run_with_image_does_not_build(
    write_config: Callable[..., Path], fake_run: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_sandbox.engine.ensure_image", lambda *_a, **_k: pytest.fail("should not build"))
    result = CliRunner().invoke(cli, ["run", "--config", str(write_config())])
    assert result.exit_code == 3, result.output


def test_run_hands_temp_dir_to_teardown(
    write_config: Callable[..., Path], fake_run: dict[str, Any], tmp_path: Path
) -> None:
    result = CliRunner().invoke(cli, ["run", "--config", str(write_config())])
    assert result.exit_code == 3, result.output
    teardown = fake_run["teardown"]
    # The detached teardown needs the compose file and deletes the directory itself
    assert "compose.yaml" in teardown["files"]
    assert teardown["log_file"] == tmp_path / "state" / "agent-sandbox" / "teardown.log"


def test_run_cleans_up_when_build_fails(
    write_config: Callable[..., Path], fake_run: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[Path] = []
    real_mkdtemp = tempfile.mkdtemp

    def mkdtemp(**kwargs: Any) -> str:
        path = real_mkdtemp(**kwargs)
        created.append(Path(path))
        return path

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise EngineError("build broke")

    monkeypatch.setattr("tempfile.mkdtemp", mkdtemp)
    monkeypatch.setattr("agent_sandbox.engine.ensure_image", fail)
    config = write_config('[agent]\nbuild = "FROM x"\n[proxy]\npresets = ["debian"]')
    result = CliRunner().invoke(cli, ["run", "--config", str(config)])
    assert result.exit_code == 1
    assert "build broke" in result.output
    assert created
    assert not any(p.exists() for p in created)


def test_render_with_host_dns_pins_names(write_config: Callable[..., Path], monkeypatch: pytest.MonkeyPatch) -> None:
    def resolve(host: str, *_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr("agent_sandbox.hostdns.socket.getaddrinfo", resolve)
    config = write_config('[agent]\nimage = "i"\n[proxy]\nallowed_domains = ["ai.syss.intern"]\nhost_dns = true')
    result = CliRunner().invoke(cli, ["render", "--config", str(config)])
    assert result.exit_code == 0, result.output
    compose = json.loads(result.output.split("# squid.conf\n")[0].removeprefix("# compose.yaml\n"))
    assert compose["services"]["proxy"]["extra_hosts"] == ["ai.syss.intern:10.1.2.3"]


def test_run_with_host_dns_seeds_the_hosts_file(
    write_config: Callable[..., Path], fake_run: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Squid's hosts_file reads one file only, so the host_dns pin must land
    # in the dynamic hosts file; /etc/hosts is no longer consulted
    def resolve(host: str, *_args: Any, **_kwargs: Any) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr("agent_sandbox.hostdns.socket.getaddrinfo", resolve)
    config = write_config('[agent]\nimage = "i"\n[proxy]\nallowed_domains = ["ai.syss.intern"]\nhost_dns = true')
    result = CliRunner().invoke(cli, ["run", "--config", str(config)])
    assert result.exit_code == 3, result.output
    hosts = fake_run["teardown"]["cleanup"] / "dynamic" / "hosts"
    assert hosts.read_text() == "10.1.2.3\tai.syss.intern\n"


def test_run_registers_session_while_agent_runs(
    write_config: Callable[..., Path], fake_run: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = SessionRegistry(tmp_path / "state" / "agent-sandbox" / "sessions")
    during: list[Any] = []

    def _run(self: ComposeProject, *, run_args: tuple[str, ...], command: tuple[str, ...]) -> int:
        during.extend(registry.sessions())
        fake_run["compose"] = json.loads(self.file.read_text())
        return 0

    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.run", _run)
    result = CliRunner().invoke(cli, ["run", "--config", str(write_config())])
    assert result.exit_code == 0, result.output
    [session] = during
    assert session.cwd == Path.cwd()
    assert session.allowlist.entries() == []
    assert session.default_ports == (80, 443)
    assert (
        f"{session.allowlist.directory}:/etc/squid/agent-sandbox:ro,Z"
        in fake_run["compose"]["services"]["proxy"]["volumes"]
    )
    assert registry.sessions() == []


def test_allow_adds_exceptions_and_reloads(
    live_session: Session, reloads: list[str], host_resolver: dict[str, list[str]]
) -> None:
    host_resolver["pypi.org"] = ["151.101.0.223"]
    result = CliRunner().invoke(cli, ["allow", "pypi.org", "10.0.0.0/8"])
    assert result.exit_code == 0, result.output
    assert live_session.allowlist.entries() == ["pypi.org", "10.0.0.0/8"]
    assert reloads == ["agent-sandbox-abcd1234"]
    assert "pypi.org" in result.output
    # Resolvable, non-wildcard domains are pinned so Squid does not have to
    # resolve them itself, which fails in environments where host_dns is set
    assert live_session.allowlist.pins() == {"pypi.org": ["151.101.0.223"]}


def test_allow_skips_pinning_for_wildcards_and_unresolvable_names(
    live_session: Session, reloads: list[str], host_resolver: dict[str, list[str]]
) -> None:
    host_resolver["known.com"] = ["10.0.0.1"]
    result = CliRunner().invoke(cli, ["allow", ".wild.com", "known.com", "missing.com"])
    assert result.exit_code == 0, result.output
    # Wildcards cannot be pinned, failed lookups fall back to Squid's resolver
    assert live_session.allowlist.pins() == {"known.com": ["10.0.0.1"]}


def test_revoke_also_unpins_the_name(
    live_session: Session, reloads: list[str], host_resolver: dict[str, list[str]]
) -> None:
    host_resolver["pypi.org"] = ["151.101.0.223"]
    host_resolver["github.com"] = ["140.82.114.4"]
    CliRunner().invoke(cli, ["allow", "pypi.org", "github.com"])
    reloads.clear()
    result = CliRunner().invoke(cli, ["revoke", "pypi.org"])
    assert result.exit_code == 0, result.output
    assert live_session.allowlist.pins() == {"github.com": ["140.82.114.4"]}


def test_allow_nothing_new_skips_reload(live_session: Session, reloads: list[str]) -> None:
    live_session.allowlist.add(["pypi.org"])
    result = CliRunner().invoke(cli, ["allow", "-s", "abcd1234", "pypi.org"])
    assert result.exit_code == 0, result.output
    assert reloads == []


def test_allow_rejects_invalid_destination(live_session: Session, reloads: list[str]) -> None:
    result = CliRunner().invoke(cli, ["allow", "pypi.org:0"])
    assert result.exit_code == 2
    assert "Invalid destination" in result.output
    assert live_session.allowlist.entries() == []
    assert reloads == []


def test_allow_without_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    result = CliRunner().invoke(cli, ["allow", "pypi.org"])
    assert result.exit_code == 1
    assert "No running sessions" in result.output


def test_allow_reports_reload_failure(live_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(self: ComposeProject) -> None:
        raise EngineError("Reloading the proxy failed: boom")

    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.reload_proxy", fail)
    result = CliRunner().invoke(cli, ["allow", "pypi.org"])
    assert result.exit_code == 1
    assert "boom" in result.output


def test_revoke_removes_exceptions_and_reloads(live_session: Session, reloads: list[str]) -> None:
    live_session.allowlist.add(["pypi.org", "github.com"])
    result = CliRunner().invoke(cli, ["revoke", "pypi.org", "nothere.com"])
    assert result.exit_code == 0, result.output
    assert live_session.allowlist.entries() == ["github.com"]
    assert reloads == ["agent-sandbox-abcd1234"]
    assert "nothere.com" in result.output


def test_sessions_lists_running_sessions(live_session: Session) -> None:
    live_session.allowlist.add(["pypi.org"])
    result = CliRunner().invoke(cli, ["sessions"])
    assert result.exit_code == 0, result.output
    assert "abcd1234" in result.output
    assert str(live_session.cwd) in result.output
    assert "pypi.org" in result.output


def test_sessions_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    result = CliRunner().invoke(cli, ["sessions"])
    assert result.exit_code == 0
    assert "No running sessions" in result.output


ACCESS_LOG = """\
1793872474.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT pypi.org:443 - HIER_NONE/- text/html
1793872475.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT pypi.org:443 - HIER_NONE/- text/html
1793872476.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT github.com:443 - HIER_NONE/- text/html
"""


def test_blocked_lists_denials_not_allowed_since(live_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: ACCESS_LOG)
    live_session.allowlist.add(["github.com"])
    result = CliRunner().invoke(cli, ["blocked"])
    assert result.exit_code == 0, result.output
    [line] = [line for line in result.output.splitlines() if "pypi.org" in line]
    assert line.split()[0] == "2"
    assert "github.com" not in result.output


def test_allow_all_adds_every_blocked_destination(
    live_session: Session,
    reloads: list[str],
    host_resolver: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: ACCESS_LOG)
    host_resolver["pypi.org"] = ["151.101.0.223"]
    host_resolver["github.com"] = ["140.82.114.4"]
    result = CliRunner().invoke(cli, ["allow", "--all"])
    assert result.exit_code == 0, result.output
    assert sorted(live_session.allowlist.entries()) == ["github.com", "pypi.org"]
    assert reloads == ["agent-sandbox-abcd1234"]


def test_allow_all_skips_already_allowed(
    live_session: Session,
    reloads: list[str],
    host_resolver: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: ACCESS_LOG)
    host_resolver["pypi.org"] = ["151.101.0.223"]
    live_session.allowlist.add(["github.com"])
    result = CliRunner().invoke(cli, ["allow", "--all"])
    assert result.exit_code == 0, result.output
    assert sorted(live_session.allowlist.entries()) == ["github.com", "pypi.org"]


def test_allow_all_with_nothing_blocked(
    live_session: Session, reloads: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: "")
    result = CliRunner().invoke(cli, ["allow", "--all"])
    assert result.exit_code == 0, result.output
    assert "Nothing blocked" in result.output
    assert reloads == []


def test_allow_all_rejects_destinations(live_session: Session) -> None:
    result = CliRunner().invoke(cli, ["allow", "--all", "pypi.org"])
    assert result.exit_code == 2
    assert "takes no DESTINATIONS" in result.output


def test_allow_requires_destinations_or_all(live_session: Session) -> None:
    result = CliRunner().invoke(cli, ["allow"])
    assert result.exit_code == 2
    assert "DESTINATIONS" in result.output or "--all" in result.output


def test_blocked_nothing(live_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: "")
    result = CliRunner().invoke(cli, ["blocked"])
    assert result.exit_code == 0
    assert "Nothing blocked" in result.output


def _complete(args: list[str], incomplete: str) -> list[CompletionItem]:
    return ShellComplete(cli, {}, "agent-sandbox", "_AGENT_SANDBOX_COMPLETE").get_completions(args, incomplete)


@pytest.mark.parametrize("command", ["allow", "revoke", "blocked"])
def test_complete_session_ids(live_session: Session, command: str) -> None:
    [item] = _complete([command, "--session"], "ab")
    assert item.value == "abcd1234"
    assert item.help == str(live_session.cwd)
    assert _complete([command, "-s"], "zz") == []


def test_complete_revoke_offers_current_exceptions(live_session: Session) -> None:
    live_session.allowlist.add(["pypi.org", "github.com", "10.0.0.0/8"])
    assert [i.value for i in _complete(["revoke"], "p")] == ["pypi.org"]
    assert [i.value for i in _complete(["revoke", "-s", "abcd1234", "pypi.org"], "")] == ["github.com", "10.0.0.0/8"]


def test_complete_revoke_without_matching_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Completion must stay quiet instead of failing in the user's shell
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert _complete(["revoke"], "") == []


@pytest.fixture
def fake_serve(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    seen: dict[str, Any] = {}

    def run_app(app: Any, *, host: str, port: int, **_kwargs: Any) -> None:
        seen.update(app=app, host=host, port=port)

    monkeypatch.setattr("aiohttp.web.run_app", run_app)
    return seen


def test_webui_prints_url_with_token(fake_serve: dict[str, Any]) -> None:
    result = CliRunner().invoke(cli, ["webui", "--port", "9000"])
    assert result.exit_code == 0, result.output
    assert fake_serve["host"] == "127.0.0.1"
    assert fake_serve["port"] == 9000
    [url] = [word for word in result.output.split() if word.startswith("http://")]
    assert url.startswith("http://127.0.0.1:9000/?token=")
    assert len(url.split("token=")[1]) >= 32


def test_webui_without_extra_installed(fake_serve: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "aiohttp", None)
    monkeypatch.delitem(sys.modules, "agent_sandbox.webui.server", raising=False)
    result = CliRunner().invoke(cli, ["webui"])
    assert result.exit_code == 1
    assert "agent-sandbox[webui]" in result.output


def test_webui_reports_busy_port(fake_serve: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def busy(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(98, "Address already in use")

    monkeypatch.setattr("aiohttp.web.run_app", busy)
    result = CliRunner().invoke(cli, ["webui"])
    assert result.exit_code == 1
    assert "Address already in use" in result.output


def test_console_scripts() -> None:
    ours = [ep for ep in entry_points(group="console_scripts") if ep.value.startswith("agent_sandbox")]
    scripts = {ep.name: ep.value for ep in ours}
    assert scripts == {"agent-sandbox": "agent_sandbox.__main__:main", "asx": "agent_sandbox.__main__:main"}


def test_allow_all_keeps_ports_beyond_the_defaults(
    live_session: Session,
    reloads: list[str],
    host_resolver: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = ACCESS_LOG + "1793872477.321 0 10.89.0.3 TCP_DENIED/403 3385 CONNECT db.internal:5432 - HIER_NONE/- -\n"
    monkeypatch.setattr("agent_sandbox.engine.ComposeProject.proxy_access_log", lambda self: log)
    result = CliRunner().invoke(cli, ["allow", "--all"])
    assert result.exit_code == 0, result.output
    assert sorted(live_session.allowlist.entries()) == ["db.internal:5432", "github.com", "pypi.org"]
