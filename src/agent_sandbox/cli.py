"""Command line interface."""

# Avoid top level imports in this file for optimal start up times
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from click.shell_completion import CompletionItem

    from agent_sandbox.accesslog import Denial
    from agent_sandbox.config import Config
    from agent_sandbox.engine import ComposeProject
    from agent_sandbox.session import Session, SessionRegistry

_CONFIG_OPTION = click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path, dir_okay=False),
    help="Config file. Default: $XDG_CONFIG_HOME/agent-sandbox/config.toml, then /etc/agent-sandbox/config.toml.",
)


@click.group()
@click.option("-v", "--verbose", count=True, help="Enable debug output.")
def cli(verbose: int) -> None:
    """Run an agent in a container whose only network access is an allowlisting proxy."""
    from agent_sandbox.log import setup_logging

    setup_logging(verbose)


def _load(config_path: Path | None) -> "Config":
    import os

    from agent_sandbox.config import ConfigError, find_config, load_config

    try:
        return load_config(config_path or find_config(os.environ))
    except ConfigError as e:
        raise click.UsageError(str(e)) from e


def _write_project(config: "Config", directory: Path) -> Path:
    """Write compose file and squid.conf to `directory`, return the compose file path."""
    import json
    import os

    from agent_sandbox.allowlist import DynamicAllowlist
    from agent_sandbox.compose import build_compose
    from agent_sandbox.config import ConfigError
    from agent_sandbox.session import COMPOSE_FILE, DYNAMIC_DIR
    from agent_sandbox.squid import render_squid_conf

    squid_conf = directory / "squid.conf"
    squid_conf.write_text(render_squid_conf(config.proxy))
    dynamic_dir = directory / DYNAMIC_DIR
    allowlist = DynamicAllowlist(dynamic_dir)
    allowlist.create()
    proxy_hosts = None
    if config.proxy.host_dns:
        from agent_sandbox.hostdns import pinnable_names, resolve_on_host

        proxy_hosts = resolve_on_host(pinnable_names(config.proxy))
        # Seed the hosts file Squid reads; /etc/hosts is no longer the source
        allowlist.pin_hosts(proxy_hosts)
    try:
        compose = build_compose(
            config,
            squid_conf=squid_conf,
            dynamic_dir=dynamic_dir,
            environ=os.environ,
            cwd=Path.cwd(),
            home=Path.home(),
            proxy_hosts=proxy_hosts,
        )
    except ConfigError as e:
        raise click.UsageError(str(e)) from e
    compose_file = directory / COMPOSE_FILE
    # JSON is valid YAML, which spares us a YAML dependency. The file can hold
    # secrets passed via env, so keep it private.
    compose_file.touch(mode=0o600)
    compose_file.write_text(json.dumps(compose, indent=2) + "\n")
    return compose_file


def _prepare_project(config: "Config", engine: str, *, rebuild: bool) -> "tuple[ComposeProject, Path]":
    """Build the image if needed and write the project to a new temporary directory."""
    import secrets
    import shutil
    import tempfile

    from agent_sandbox import engine as engines
    from agent_sandbox.session import PROJECT_PREFIX

    tmp = Path(tempfile.mkdtemp(prefix=PROJECT_PREFIX))
    try:
        if config.agent.build is not None:
            # Separate empty context, the compose file may hold secrets
            context = tmp / "build"
            context.mkdir()
            engines.ensure_image(engine, config.agent.image_ref, config.agent.build, context=context, rebuild=rebuild)
        project = engines.ComposeProject(
            engine=engine, file=_write_project(config, tmp), name=f"{PROJECT_PREFIX}{secrets.token_hex(4)}"
        )
    except BaseException as e:
        shutil.rmtree(tmp, ignore_errors=True)
        if isinstance(e, engines.EngineError):
            raise click.ClickException(str(e)) from e
        raise
    return project, tmp


# Stop parsing our own options once the command starts, so its options
# (e.g. `-c`) are passed on instead of being taken as ours
@cli.command(context_settings={"allow_interspersed_args": False})
@_CONFIG_OPTION
@click.option("--engine", type=click.Choice(["podman", "docker"]), help="Override the configured engine.")
@click.option("--rebuild", is_flag=True, help="Rebuild the agent image from `agent.build` even if it exists.")
@click.argument("command", nargs=-1, type=click.UNPROCESSED)
def run(config_path: Path | None, engine: str | None, rebuild: bool, command: tuple[str, ...]) -> None:
    """Start the proxy and run COMMAND in the agent container.

    Without COMMAND, the configured command runs, or the image default if none
    is configured. Example: `agent-sandbox run claude --dangerously-skip-permissions`.
    """
    import logging
    import os
    from datetime import datetime

    from agent_sandbox import engine as engines
    from agent_sandbox.config import ConfigError, state_dir
    from agent_sandbox.session import Session

    log = logging.getLogger("agent_sandbox.cli")
    config = _load(config_path)
    command = command or config.agent.command
    try:
        engine = engines.detect_engine(engine or config.engine)
    except ConfigError as e:
        raise click.UsageError(str(e)) from e

    project, tmp = _prepare_project(config, engine, rebuild=rebuild)
    session = Session(
        name=project.name,
        engine=engine,
        directory=tmp,
        cwd=Path.cwd(),
        pid=os.getpid(),
        started=datetime.now().astimezone(),
        default_ports=config.proxy.default_ports(),
    )
    registry = _registry()
    log.info("Starting %s with %s compose", project.name, engine)
    try:
        registry.register(session)
        code = project.run(run_args=config.agent.run_args, command=command)
    except engines.EngineError as e:
        raise click.ClickException(str(e)) from e
    finally:
        registry.unregister(session.name)
        # Deletes tmp once the project is down, so no context manager here
        project.teardown_detached(log_file=state_dir(os.environ) / "teardown.log", cleanup=tmp)
    raise SystemExit(code)


@cli.command()
@_CONFIG_OPTION
def render(config_path: Path | None) -> None:
    """Print the generated compose file and squid.conf without running anything."""
    import tempfile

    config = _load(config_path)
    with tempfile.TemporaryDirectory(prefix="agent-sandbox-") as tmp:
        compose_file = _write_project(config, Path(tmp))
        click.echo("# compose.yaml")
        click.echo(compose_file.read_text(), nl=False)
        click.echo("# squid.conf")
        click.echo((Path(tmp) / "squid.conf").read_text(), nl=False)


@cli.command()
def presets() -> None:
    """List the domain presets usable in `proxy.presets`."""
    from agent_sandbox.presets import PRESETS

    for name, domains in sorted(PRESETS.items()):
        click.echo(f"{click.style(name, bold=True)}: {' '.join(domains)}")


def _registry() -> "SessionRegistry":
    import os

    from agent_sandbox.config import state_dir
    from agent_sandbox.session import SessionRegistry

    return SessionRegistry(state_dir(os.environ) / "sessions")


def _select(name: str | None) -> "Session":
    from agent_sandbox.session import SessionError, select_session

    try:
        return select_session(_registry().sessions(), name, Path.cwd())
    except SessionError as e:
        raise click.ClickException(str(e)) from e


def _complete_session(_ctx: click.Context, _param: click.Parameter, incomplete: str) -> "list[CompletionItem]":
    from click.shell_completion import CompletionItem

    return [
        CompletionItem(s.short_id, help=str(s.cwd)) for s in _registry().sessions() if s.short_id.startswith(incomplete)
    ]


def _complete_exception(ctx: click.Context, _param: click.Parameter, incomplete: str) -> "list[CompletionItem]":
    """Offer the exceptions of the selected session that are not on the command line yet."""
    from click.shell_completion import CompletionItem

    from agent_sandbox.session import SessionError, select_session

    try:
        session = select_session(_registry().sessions(), ctx.params.get("session_name"), Path.cwd())
    except SessionError:
        return []
    given = set(ctx.params.get("destinations") or ())
    return [CompletionItem(e) for e in session.allowlist.entries() if e.startswith(incomplete) and e not in given]


_SESSION_OPTION = click.option(
    "-s",
    "--session",
    "session_name",
    metavar="ID",
    shell_complete=_complete_session,
    help="Session to act on (see `sessions`). Default: the only one, else the only one started in this directory.",
)


@cli.command()
def sessions() -> None:
    """List running sessions and the exceptions added to them."""
    running = _registry().sessions()
    if not running:
        click.echo("No running sessions")
    for session in running:
        started = session.started.astimezone().strftime("%Y-%m-%d %H:%M")
        click.echo(f"{click.style(session.short_id, bold=True)}  {started}  {session.cwd}")
        if entries := session.allowlist.entries():
            click.echo(f"  allowed: {' '.join(entries)}")


@cli.command()
@_SESSION_OPTION
def blocked(session_name: str | None) -> None:
    """List destinations the proxy denied, newest first.

    Destinations allowed since are left out.
    """
    for denial in _blocked(_select(session_name)):
        port = "" if denial.port is None else str(denial.port)
        click.echo(f"{denial.count:>5}  {denial.last_seen.strftime('%H:%M:%S')}  {port:>5}  {denial.host}")


def _blocked(session: "Session") -> "list[Denial]":
    """Return the session's blocked destinations, echoing a note if there are none."""
    from agent_sandbox.control import blocked_destinations
    from agent_sandbox.engine import EngineError

    try:
        denials = blocked_destinations(session)
    except EngineError as e:
        raise click.ClickException(str(e)) from e
    if not denials:
        click.echo("Nothing blocked")
    return denials


def _change_allowlist(session: "Session", destinations: Iterable[str], *, add: bool) -> None:
    from agent_sandbox.config import ConfigError
    from agent_sandbox.control import change_allowlist

    try:
        change = change_allowlist(session, destinations, add=add)
    except ConfigError as e:
        raise click.UsageError(str(e)) from e
    verb, unchanged = ("allowed", "already allowed") if add else ("revoked", "not a dynamic exception")
    for entry in change.changed:
        click.echo(f"{verb}: {entry}")
    for entry in change.unchanged:
        click.echo(f"{unchanged}: {entry}")
    if change.reload_error:
        raise click.ClickException(
            f"{change.reload_error}. The change is saved and applies on the next successful reload."
        )
    if change.changed:
        click.echo(f"Reloaded the proxy of session {session.short_id}")


@cli.command()
@_SESSION_OPTION
@click.option("--all", "allow_all", is_flag=True, help="Allow every destination the proxy has denied so far.")
@click.argument("destinations", nargs=-1)
def allow(session_name: str | None, allow_all: bool, destinations: tuple[str, ...]) -> None:
    """Let a running session reach DESTINATIONS until it ends.

    A destination is a domain (.example.com includes subdomains), an IP
    address or a network. Without a port, it is reachable on 80, 443 and
    `proxy.allowed_ports`. With one (db.internal:5432, [fd00::1]:22), only on
    that port.
    """
    if allow_all and destinations:
        raise click.UsageError("--all takes no DESTINATIONS")
    if not allow_all and not destinations:
        raise click.UsageError("Pass DESTINATIONS or --all")
    session = _select(session_name)
    if allow_all:
        from agent_sandbox.control import denial_destination

        # dict.fromkeys dedupes while preserving newest-first order
        destinations = tuple(dict.fromkeys(denial_destination(session, d) for d in _blocked(session)))
        if not destinations:
            return
    _change_allowlist(session, destinations, add=True)


@cli.command()
@_SESSION_OPTION
@click.argument("destinations", nargs=-1, required=True, shell_complete=_complete_exception)
def revoke(session_name: str | None, destinations: tuple[str, ...]) -> None:
    """Remove exceptions added with `allow`.

    New connections are refused right away, open ones stay up.
    """
    _change_allowlist(_select(session_name), destinations, add=False)


@cli.command()
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Address to listen on. Anything but loopback lets the network reach shells in your sandboxes.",
)
@click.option("--port", default=8642, show_default=True, type=click.IntRange(1, 65535), help="Port to listen on.")
@click.option("--open", "open_browser", is_flag=True, help="Open the UI in the default browser.")
def webui(host: str, port: int, open_browser: bool) -> None:
    """Watch and manage running sessions in the browser.

    Shows each session's blocked destinations as they come in, lets you allow
    and revoke destinations, and opens shells in the containers. Prints a URL
    with a secret token; keep it to yourself, it grants all of that.
    """
    try:
        from agent_sandbox.webui.server import serve
    except ImportError as e:
        raise click.ClickException(
            "The web UI needs extra dependencies, install agent-sandbox[webui], "
            "e.g. `uv tool install 'agent-sandbox[webui]'`"
        ) from e

    def announce(url: str) -> None:
        click.echo(f"Open {click.style(url, bold=True)}")
        click.echo("Press Ctrl+C to stop")
        if open_browser:
            import webbrowser

            webbrowser.open(url)

    try:
        serve(_registry(), host=host, port=port, announce=announce)
    except OSError as e:
        raise click.ClickException(f"Cannot listen on {host}:{port}: {e}") from e
