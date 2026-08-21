# fx-local

[fx](https://github.com/vercel-labs/fx) — a small Zig coding agent, forked away
from Vercel's hosted services and running model inference on our own hardware.
It needs no Vercel account, API, SDK, login, sandbox, upgrade service, or model
gateway. Public network access exists only when the agent explicitly uses our
local `web_search` or `web_fetch` MCP tools.

    fx-local                 # interactive TUI
    fx-local ask "..."       # one-shot
    serve-web                # the same agent as a terminal in the browser

## Why a bridge is needed

fx does not speak OpenAI chat-completions. It speaks the Vercel AI Gateway
protocol: it POSTs an AI-SDK LanguageModel v4 request to
`/v3/ai/language-model` and reads back AI-SDK SSE events (`text-delta`,
`tool-input-delta`, `finish`, ...). Our vLLM server speaks OpenAI.

`gateway_shim.py` sits on loopback and translates both directions:

    fx  --(AI-SDK v4)-->  gateway_shim.py  --(OpenAI)-->  local model router
        <--(AI-SDK SSE)--                  <--(SSE)-----

It also serves the model catalog (`/coding-agent/v1/models`) that fx reads at
startup, so `/models` and `fx models` list what we actually serve.

Three translation details are load-bearing:

- **One system message.** fx opens a turn with ~8 separate system messages;
  the Qwen chat template accepts exactly one, at the front, and otherwise
  fails the whole request with *"System message must be at the beginning."*
  The leading run is merged; a later system message becomes a user turn.
- **Reasoning effort.** The Qwen3.8 template defaults to `xhigh` and will spend
  the entire output budget thinking. Only `chat_template_kwargs` is honoured —
  a top-level `reasoning_effort` is silently ignored.
- **Unknown model ids fail closed.** The reviewer is patched to a model we
  serve. Every other unknown id is a configuration error, never a silent route
  to whichever model the router listed first.

## The vendored fx tree

`fx/` is fx's source: Vercel's Apache-2.0 tree, vendored at a pinned commit. It
is **not part of this repository** &mdash; `.gitignore` excludes it, and
`vendor.sh` fetches and re-inits it fresh, as a local git repo with no remote,
so this repo carries only the patches, never a copy of someone else's source.
`build.sh` calls `vendor.sh` automatically on a clean checkout.

`localize.py` applies our changes to the vendored tree and is idempotent:

- every gateway default points at the bridge instead of `ai-gateway.vercel.sh`
- the default model is the one we serve
- credential resolution uses the launcher's random local bridge token before
  any stock source, so fx never demands a Vercel login or sends an old hosted
  credential to the bridge
- auto-upgrade is off, and the release CDN points at a closed loopback port so
  an upgrade cannot silently replace this patched binary with the stock one

On a fresh clone:

    ./vendor.sh   # fetch + pin fx source (the only step that touches the network)
    ./build.sh    # apply patches and build (also runs vendor.sh if fx/ is missing)

Rebuild after editing:

    ./build.sh

Run the complete deterministic local gate:

    ./test.sh       # Python tests, shell syntax, build, format, full Zig tests
    ./verify.sh     # live bridge, startup, auth, MCP catalog, and model turn

## Web tools

Both of fx's built-in web tools are compiled out, for different reasons:

- **`web_search` was a vendor API.** It ran as a *gateway-provider* tool: the
  Vercel gateway itself called Perplexity or Parallel and returned results, so
  it could never work against our bridge and meant a paid third party.
- **`web_fetch` opened its own TLS sockets from inside the agent.** It is
  removed from the builtin tool registry, which drops it from advertisement and
  dispatch alike.

Web access now comes entirely from our own code, mirroring pi's `web.ts`
extension, as a stdio MCP server in `mcp/web_server.py` registered under `web`
in `~/.fx/mcp.json`. The launcher keeps that entry pointed at the current
checkout without overwriting other MCP entries (`FXLOCAL_WEB_ENABLED=0` skips
this registration):

    web_search   DuckDuckGo's HTML endpoint, no API key, parsed locally
    web_fetch    plain HTTP(S) GET, HTML converted to markdown or text locally

Search finds pages; fetch reads them. Same caps, formats, and selector support
as the pi extension. MCP is fx's real extension point, so this is the same role
`extensions/web.ts` plays in pi rather than a patch to the Zig source.

DuckDuckGo occasionally answers with a bot-check page instead of results; the
server detects that and says so rather than returning silently empty.

The fetcher accepts public HTTP(S) destinations only. It rejects URL
credentials, loopback, private, link-local, multicast, reserved, and metadata
addresses; applies the same checks after redirects; ignores inherited proxy
settings; and marks returned pages as untrusted external content. This keeps
the useful public web tool without turning it into an internal-network probe.

The source-routing prompt's "for questions about fx, fetch https://fx.sh/llms.txt
first" line is also gone: this tree *is* the fx source, so the lookup was both an
unnecessary trip off the machine and wrong, since those docs describe stock fx
rather than this build.

## The web terminal

The WebAssembly build that `fx.sh/try` runs **cannot** be used here. Its
workspace adapter is required by the SDK to be `ephemeral: true` with
`gitAvailable: false` and no filesystem, so a browser fx would never see
`/project/inniang` — it only gets an in-memory shell.

`webterm.py` therefore serves the *real* binary: fx runs in a PTY on this host,
in the real workspace, and the browser is only a terminal (xterm.js, vendored
under `web/vendor/`, so the page loads nothing from a CDN).

    ./serve-web

It binds loopback and requires the token in the URL it prints. Reach it from a
laptop through an SSH tunnel — never expose the port, since the socket hands
out an interactive process.

Install its pinned Python dependencies in an isolated environment if needed:

    python3 -m venv .venv-web
    .venv-web/bin/pip install -r requirements-web.txt
    FXWEB_PYTHON="$PWD/.venv-web/bin/python" ./serve-web

## Security boundary

- The model bridge binds loopback, authenticates every model/catalog request
  with a random per-user token stored as `~/.fx/local-bridge-token` (`0600`),
  and accepts model upstreams only on loopback or RFC1918/ULA private networks.
- Model redirects are checked against the same private-address policy. Setting
  `FXGW_ALLOW_PUBLIC_UPSTREAM=1` is an explicit escape hatch and invalidates the
  local-inference guarantee.
- The launcher defaults to `permission_mode=ask` and 24 agent steps. When
  bubblewrap is available, only the current workspace, `~/.fx`, a dedicated
  `~/.cache/fx-local`, and a private temporary directory are writable; the
  rest of the host mount tree is read-only and host processes are hidden.
  `FXLOCAL_NO_BWRAP=1` deliberately disables this outer sandbox.
- Runtime logs and optional prompt dumps are owner-only. Do not share the web
  terminal URL or bridge-token file.
- `vendor.sh` is the only required public-network build step. It checks out the
  pinned Git commit into a staging directory, verifies the exact hash, removes
  the upstream remote, then installs the tree atomically.
- The test gate runs upstream's filesystem-sensitive fixtures from local `/var/tmp`
  rather than this checkout's network filesystem; none of those tests are
  suppressed merely because `/project` has different unlink semantics. Its
  Zig test order is pinned because several upstream process tests otherwise
  race differently on every randomized run. Six cases that pass alone but
  retain cross-test process/protocol state in Zig's shared runner are skipped
  by default; `FX_RUN_SHARED_PROCESS_TESTS=1 ./test.sh` opts back into them.

## Layout

    fx-local          launcher: starts the bridge, points fx at it, execs fx
    gateway_shim.py   the protocol bridge
    configure_mcp.py  atomic, preserving installer for the local web MCP entry
    mcp/              local web_search + web_fetch, as a stdio MCP server
    webterm.py        PTY-backed web terminal
    serve-web         launcher for the web terminal
    vendor.sh         fetches + pins fx source (not committed here)
    build.sh          vendors if needed, applies patches, builds
    localize.py       applies our patches to fx/
    patches/          source assets copied into the vendored tree by localize.py
    fx/               vendored fx source, gitignored, no git remote
    web/vendor/       xterm.js assets (MIT), served locally, with their LICENSE
    logs/             bridge log, pidfile, build logs (gitignored)
    test.sh           complete deterministic local test gate
    requirements-web.txt  pinned optional browser-terminal dependencies

## Note

- Removed runtime dependency on Vercel APIs, SDKs, authentication, upgrades, and hosted web tools.
- Added authenticated loopback model bridge with private-upstream enforcement and cancellation propagation.
- Added safe local web_search/web_fetch MCP with SSRF, redirect, proxy, and prompt-injection protections.
- Defaulted agent permissions to ask, capped steps, and added Bubblewrap isolation.
- Hardened web terminal authentication, CSP, session limits, input bounds, and process cleanup.
- Added reproducible vendoring, pinned web dependencies, security tests, and a deterministic local test gate.
- Fixed usage reporting, model metadata, unknown-model handling, logs, credentials, and portability.
