# Agent Sandbox

Run an agent in a sandboxed environment.

Run an agent in a container whose only network access is an allowlisting
HTTP proxy.

## How it works

`agent-sandbox run` generates a compose project with two services:

- `proxy`: a Squid container attached to an internal network and an egress
  network. It only lets requests to `allowed_domains` and the domains of the
  configured `presets` through (HTTP on port 80, HTTPS via CONNECT on port
  443).
- `agent`: your image, or one built from a Dockerfile (`agent.build_file`,
  or inline as `agent.build`). It is attached to the internal network only,
  so it has no route to the outside, and `HTTP_PROXY`/`HTTPS_PROXY` (plus
  lowercase variants) point at the proxy.

The tool then runs `podman compose run --rm agent` (or `docker compose`).
When the agent exits, `compose down` removes the project in the background, so
you get your prompt back right away; its output goes to
`$XDG_STATE_HOME/agent-sandbox/teardown.log` (default `~/.local/state/...`).
Every invocation gets a random project name, so several sandboxes can run side
by side.

## Configuration

The config is TOML and is looked up in this order, first match wins:

1. `--config PATH`
2. `$XDG_CONFIG_HOME/agent-sandbox/config.toml` (default `~/.config/...`)
3. `/etc/agent-sandbox/config.toml`

See [`examples/config.toml`](examples/config.toml) for all options. [`examples/Dockerfile`](examples/Dockerfile)
builds an agent image with Claude Code, Codex, Hermes, Pi, OpenCode, Maki, mise and toolchains for
JavaScript, Rust, Go and C/C++; its header shows the matching config. Unknown
keys are rejected to catch typos.

## Usage

```sh
agent-sandbox run                 # configured command (e.g. a shell), else image default
agent-sandbox run claude --dangerously-skip-permissions
agent-sandbox run --rebuild       # rebuild the image from the Dockerfile first
agent-sandbox run --engine docker
agent-sandbox render              # print compose file and squid.conf, run nothing
agent-sandbox presets             # list domain presets (claude-code, debian, pypi, uv, npm, jsr, ...)
agent-sandbox -v run              # debug logging
```

`asx` is a shorter alias for `agent-sandbox`, e.g. `asx run` or `asx allow pypi.org`.

Notes:

- Environment values copied from the host end up in the generated compose file.
  It lives in a private temporary directory (mode 0600) and is deleted after
  the run.
- Tools that ignore proxy environment variables will have no network access.
  That is intended.
- Besides domains, `proxy.allowed_ips` takes IP addresses and networks.
  `proxy.allowed_ports` opens destination ports beyond 80 and 443 for every
  allowed destination. To open a port for one destination only, append it:
  `db.internal:5432`, `10.0.0.5:22`, or `[fd00::1]:22` for IPv6. Such an
  entry is reachable on that port only. To reach a service on the host, allow
  `host.containers.internal` (podman) or the host's bridge address, usually
  `172.17.0.1` (docker), with its port.
- Other ports still go through the proxy: plain HTTP works, and so does
  anything that can tunnel over HTTP `CONNECT`, such as ssh with
  `ProxyCommand`. Clients that only speak raw TCP and ignore `HTTP_PROXY`
  (most database clients, for example) can't connect.
- If the host resolves names the containers can't (internal domains via VPN
  or split DNS), set `proxy.host_dns = true`. The tool then resolves the
  allowed names on the host at startup and pins them in the proxy's
  `/etc/hosts`; wildcard entries can't be pinned.
- Custom CA certificates (e.g. a TLS-inspecting corporate network) must be
  trusted inside the agent container, since the proxy only tunnels HTTPS.
  Mount the host CA bundle and set `NODE_EXTRA_CA_CERTS`/`REQUESTS_CA_BUNDLE`;
  `examples/config.toml` has a commented example.
- Images from `agent.build`/`agent.build_file` are built by the tool itself,
  with normal network access (not through the proxy), and tagged
  `localhost/agent-sandbox:<hash>`. Old tags are not cleaned up;
  `podman image prune` takes care of them.
- The compose file is written as JSON, which compose parses as YAML. Every
  `$` in it is escaped as `$$`, so values from the config are taken literally
  instead of being expanded from the host environment by compose. To pass a
  host variable, use a bare `NAME` in `agent.env`.

## Allowing destinations at runtime

When the agent hits a blocked destination, you can open it for the running
session from another terminal, without restarting:

```sh
agent-sandbox sessions                 # running sessions and their exceptions
agent-sandbox blocked                  # what the proxy denied, newest first
agent-sandbox allow pypi.org .pythonhosted.org
agent-sandbox allow db.internal:5432   # this port only
agent-sandbox allow --all              # unblock everything `blocked` just listed
agent-sandbox revoke pypi.org
agent-sandbox allow -s 1a2b3c4d 10.0.0.5   # pick a session by its ID
```

Without `--session`, the commands act on the only running session, or on the
only one started in the current directory.

Shell completion covers session IDs and, for `revoke`, the session's current
exceptions. Enable it with Click's mechanism, e.g. for bash:
`eval "$(_AGENT_SANDBOX_COMPLETE=bash_source agent-sandbox)"` (`zsh_source`
and `fish_source` work the same way).

A destination is a domain (a leading dot includes subdomains), an IP address
or a network. Without a port, it is reachable on 80, 443 and
`proxy.allowed_ports`; with one (`db.internal:5432`, `[fd00::1]:22`), only on
that port. `blocked` shows the port of each denied request, and `allow --all`
adds it where needed. Exceptions last until the session ends; to keep one,
add it to the config. Non-wildcard names are resolved on
the host and pinned for the proxy, same as `proxy.host_dns` does at startup,
so they work in environments where Squid's own resolver cannot reach a DNS
server.

How it works: each session keeps its exceptions in files in its temporary
directory, mounted read-only into the proxy. Destinations with a port become
rules in a file that squid.conf includes. `allow` and `revoke` rewrite
them and make Squid reload. Connections already open stay up, so `revoke`
only stops new ones. Nothing in the agent container can reach these files or
the commands, so the agent can't grant itself access.

## Web UI

`agent-sandbox webui` does the same from a browser tab you keep open next to
the agent: it lists the running sessions, shows what each one's proxy blocks
as it happens, lets you allow and revoke destinations, and opens a shell in
the agent or proxy container. It needs the `webui` extra:

```sh
uv tool install 'agent-sandbox[webui]'
agent-sandbox webui                    # prints a URL to open
agent-sandbox webui --open --port 9000
```

The server listens on `127.0.0.1` only. The printed URL carries a random
token, which the browser swaps for a cookie on the first visit; requests
without it are refused, as are requests under a foreign host name or from a
foreign origin. The token grants shells in your sandboxes, so don't share it.
`--host` can expose the UI to other machines, which you should only do on a
network you trust.

Shells run inside the session's agent or proxy container and end when you
close the drawer or the tab.

## Development

This project uses [uv](https://docs.astral.sh/uv/) for dependency management
and [just](https://github.com/casey/just) as a task runner.

```sh
just sync           # install dependencies
just fmt            # format code
just lint           # lint with ruff
just typecheck      # type-check with ty
just check          # lint + typecheck + format-check (no modifications)
just test           # run tests
just run [args]     # run the app
just build          # build sdist and wheel
just docs           # serve docs locally
just hooks-install  # run checks automatically on commit
just bump [level]   # tag the next version (patch/minor/major), default patch
```

## CI

GitHub Actions (`.github/workflows/ci.yml`) runs `just ci` on every push and
pull request: `check` (lint, type-check, format-check), tests, a docs
build, and a package build.

## License

MIT © Adrian Vollmer
