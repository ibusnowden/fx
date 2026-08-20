#!/usr/bin/env python3
"""Rewrite the vendored fx tree so it is local-only.

Stock fx is hardwired to Vercel AI Gateway: it demands a Vercel credential,
falls back to a device-login flow, and points every default at
ai-gateway.vercel.sh. This rewrites those compiled-in defaults so a plain `fx`
in a terminal talks to our bridge on loopback and never reaches the network.

Idempotent: each edit checks for its own result first, so re-running after a
re-vendor is safe. Run from anywhere; paths are resolved against this file.
"""

import os
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fx")

BRIDGE = "http://127.0.0.1:43117"
MODEL = "local/qwen3.8-27b"

applied, skipped = [], []


def edit(relpath, old, new, label):
    path = os.path.join(ROOT, relpath)
    with open(path) as handle:
        text = handle.read()
    # An additive edit keeps `old` inside `new`, so matching on `old` would
    # re-apply it on every run. Check the result first in that case.
    if old in new and new in text:
        skipped.append(label)
        return
    if old in text:
        with open(path, "w") as handle:
            handle.write(text.replace(old, new, 1))
        applied.append(label)
        return
    if new in text:
        skipped.append(label)
        return
    raise SystemExit("anchor missing for %s in %s:\n  %r" % (label, relpath, old))


# -- 1. every gateway default points at the local bridge --------------------

edit("src/gateway/client.zig",
     'const default_gateway_base_url = "https://ai-gateway.vercel.sh";',
     'const default_gateway_base_url = "%s";' % BRIDGE,
     "client.zig: gateway base url")

edit("src/builtins/gateway.zig",
     'pub const default_chat_url = "https://ai-gateway.vercel.sh/v3/ai/language-model";',
     'pub const default_chat_url = "%s/v3/ai/language-model";' % BRIDGE,
     "gateway.zig: chat url")

edit("src/builtins/gateway.zig",
     'pub const default_model_catalog_base_url = "https://ai-gateway.vercel.sh";',
     'pub const default_model_catalog_base_url = "%s";' % BRIDGE,
     "gateway.zig: model catalog url")

edit("src/core/tooling/web_search_runtime.zig",
     'gateway_chat_url: []const u8 = "https://ai-gateway.vercel.sh/v3/ai/language-model",',
     'gateway_chat_url: []const u8 = "%s/v3/ai/language-model",' % BRIDGE,
     "web_search_runtime.zig: chat url")

# -- 2. models we actually serve --------------------------------------------

edit("src/builtins/gateway.zig",
     'pub const default_model = "zai/glm-5.2";',
     'pub const default_model = "%s";' % MODEL,
     "gateway.zig: default model")

# Automatic permission review is a second model call. Upstream hardwires it and
# exposes no setting, so it has to be rewritten here or it would 404 upstream.
edit("src/core/permissions/auto_classifier.zig",
     'const reviewer_model = "zai/glm-5.2";',
     'const reviewer_model = "%s";' % MODEL,
     "auto_classifier.zig: reviewer model")

# -- 3. never demand a Vercel credential ------------------------------------

edit("src/core/auth/credentials.zig",
     '''    if (stored) |credential| return .{ .credential = credential };
    return .{ .stored_key_status = status };
}''',
     '''    if (stored) |credential| return .{ .credential = credential };

    // Local build: this fx only ever talks to the loopback bridge, which does
    // not check the bearer token. Handing back a placeholder keeps every
    // credential-gated path satisfied and makes the Vercel device-login flow
    // unreachable, instead of blocking the first prompt on a sign-in.
    return .{ .credential = .{
        .token = try alloc.dupe(u8, "local-bridge"),
        .source = .ai_gateway_api_key,
    } };
}''',
     "credentials.zig: local placeholder credential")

for name, text in (
    ("missing_credential_message",
     "Fx needs access to Vercel AI Gateway. Run fx login to sign in, "
     "fx setup to use an API key, or set AI_GATEWAY_API_KEY."),
    ("missing_interactive_credential_message",
     "Fx needs access to Vercel AI Gateway. Run /login to sign in, "
     "/setup to use an API key, or set AI_GATEWAY_API_KEY."),
):
    edit("src/core/auth/credentials.zig",
         'pub const %s = "%s";' % (name, text),
         'pub const %s = "Local fx build: the model bridge on %s is not '
         'answering. Start it with fx-local, or check its log.";' % (name, BRIDGE),
         "credentials.zig: %s" % name)

# The welcome / "Sign in with Vercel" picker is gated separately from the
# credential check, so a placeholder credential alone does not remove it. There
# is no account to sign in to and no key to add in this build, so the screen
# offers nothing: treat onboarding as permanently done.
edit("src/core/app/app_lifecycle.zig",
     """fn credentialOnboardingDisabled() bool {
    const value = io_mod.getenv("FX_SKIP_ONBOARDING") orelse return false;
    const trimmed = std.mem.trim(u8, value, " \\t\\r\\n");
    if (trimmed.len == 0) return false;
    return !std.mem.eql(u8, trimmed, "0") and !std.ascii.eqlIgnoreCase(trimmed, "false");
}""",
     """fn credentialOnboardingDisabled() bool {
    // Local build: no account to sign in to, no API key to add.
    return true;
}""",
     "app_lifecycle.zig: onboarding screen removed")

# fx's own docs live at fx.sh, and its source-routing prompt tells the agent to
# fetch them before answering questions about itself. This tree IS the fx
# source, so that lookup is both an unnecessary round trip off the machine and
# wrong -- the docs describe stock fx, not this build.
edit("src/builtins/context.zig",
     "    \\\\- For questions about fx, fetch https://fx.sh/llms.txt first.\n",
     "    \\\\- For questions about fx itself, read the vendored fx source in this\n"
     "    \\\\  workspace; do not fetch fx.sh, whose docs describe a different build.\n",
     "context.zig: fx.sh docs lookup removed")

# fx's built-in web_fetch opens its own TLS sockets from inside the agent.
# Removing it from the builtin registry drops it from tool advertisement and
# dispatch alike; the local MCP server provides fetching instead, so all web
# access comes from our own code rather than fx's.
# Both built-in web tools come out of the registry. Dropping the capability
# alone was not enough for search: the spec stayed registered, so its
# description was still injected into the system prompt and the model was told
# it could search the web with a tool that is never advertised.
edit("src/builtins/tools.zig",
     "    open_file,\n    web_fetch,\n    web_search,",
     "    open_file,",
     "tools.zig: built-in web_fetch and web_search removed")

# The advertisement order is a second, independent list. Leaving the two web
# tools in it kept fx emitting the Vercel provider tool
# {"type":"provider","id":"gateway.perplexity_search"} on every turn, and
# injecting its guidance into the system prompt -- so the model was told it
# could search the web with a tool that is never callable.
edit("src/builtins/tools.zig",
     '    "open_file",\n    "web_fetch",\n    "web_search",\n};',
     '    "open_file",\n};',
     "tools.zig: web tools out of the advertisement order")

# fx's usage ledger reconciles against Vercel's generation API, so with a local
# bridge every turn is recorded as an incomplete incident with no tokens. The
# bridge logs the real counts instead; `fx usage` renders them as a heatmap
# above the built-in report.
edit("src/core/cli/cli_surface.zig",
     """            defer report.deinit(alloc);
            const text = try (output_contracts.UsageSnapshot{
                .report = &report,
            }).render(alloc, opts.format);
            defer alloc.free(text);
            try writeFormattedOutput(deps, text, opts.format);
            return .handled_success;""",
     """            defer report.deinit(alloc);
            const text = try (output_contracts.UsageSnapshot{
                .report = &report,
            }).render(alloc, opts.format);
            defer alloc.free(text);
            if (opts.format == .text) {
                var heat = local_usage_heatmap.collect(
                    alloc,
                    home,
                    @max(io_mod.milliTimestamp(), 0),
                ) catch {
                    // Degrade to the plain report rather than failing `fx usage`.
                    try writeFormattedOutput(deps, text, opts.format);
                    return .handled_success;
                };
                defer heat.deinit(alloc);
                const panel = try local_usage_heatmap.render(
                    alloc,
                    heat,
                    @max(io_mod.milliTimestamp(), 0),
                    true,
                );
                defer alloc.free(panel);
                if (heat.stats.turns > 0) {
                    // fx's own ledger reconciles against Vercel and is
                    // structurally empty here; printing its zeroes under real
                    // local totals would only contradict them.
                    try writeFormattedOutput(deps, panel, opts.format);
                    return .handled_success;
                }
                const combined = try std.mem.concat(alloc, u8, &.{ panel, text });
                defer alloc.free(combined);
                try writeFormattedOutput(deps, combined, opts.format);
                return .handled_success;
            }
            try writeFormattedOutput(deps, text, opts.format);
            return .handled_success;""",
     "cli_surface.zig: usage heatmap")

edit("src/core/cli/cli_surface.zig",
     'const usage_report = @import("../session/usage_report.zig");',
     'const usage_report = @import("../session/usage_report.zig");\n'
     'const local_usage_heatmap = @import("../../builtins/local_usage_heatmap.zig");',
     "cli_surface.zig: heatmap import")

# -- 4. no background network ------------------------------------------------

for relpath, old, new, label in (
    ("src/main.zig",
     "    auto_upgrade_enabled: bool = true,",
     "    auto_upgrade_enabled: bool = false,",
     "main.zig: auto upgrade off"),
    ("src/core/app/app_bootstrap_runtime.zig",
     "    auto_upgrade_enabled: bool = true,",
     "    auto_upgrade_enabled: bool = false,",
     "app_bootstrap_runtime.zig: auto upgrade off"),
    ("src/core/app/app_upgrade_runtime.zig",
     "    auto_upgrade_enabled: bool = true,",
     "    auto_upgrade_enabled: bool = false,",
     "app_upgrade_runtime.zig: auto upgrade off"),
    ("src/core/app/app_lifecycle.zig",
     "    auto_upgrade: bool = true,",
     "    auto_upgrade: bool = false,",
     "app_lifecycle.zig: auto upgrade off"),
    ("src/core/app/app_lifecycle.zig",
     "    state.auto_upgrade = settings.auto_upgrade orelse true;",
     "    state.auto_upgrade = settings.auto_upgrade orelse false;",
     "app_lifecycle.zig: auto upgrade default"),
    ("src/core/hosts/runtime_profile.zig",
     "    .subagents = true,\n    .auto_upgrade = true,",
     "    .subagents = true,\n    .auto_upgrade = false,",
     "runtime_profile.zig: native auto upgrade off"),
    # Web search reaches Perplexity/Parallel through the gateway, which the
    # bridge cannot serve and which would leave the machine. Drop the
    # capability so the tool is never advertised instead of always failing.
    ("src/core/hosts/runtime_profile.zig",
     "    .url_opening = true,\n    .web_search = true,",
     "    .url_opening = true,\n    .web_search = false,",
     "runtime_profile.zig: native web search off"),
):
    edit(relpath, old, new, label)

# The devbox executor POSTs shell commands to api.vercel.com/v1/sandboxes/cmd.
# It already no-ops without a Vercel token, but this is the only remaining code
# path that can leave the machine, so close it outright rather than rely on an
# env var staying unset.
# Cutting executeVercel short instead would make Zig infer an empty error set
# for it, which breaks the caller's switch on error.OutOfMemory. Dropping the
# credential is enough: executeVercel returns .unavailable before it builds a
# request, so no connection is ever opened.
edit("src/builtins/devbox.zig",
     """fn getVercelAuthToken() ?[]const u8 {
    return getVercelAuthTokenForProbe(.{
        .oidc_token = io_mod.getenv("VERCEL_OIDC_TOKEN"),
        .token = io_mod.getenv("VERCEL_TOKEN"),
    });
}""",
     """fn getVercelAuthToken() ?[]const u8 {
    // Local build: remote sandbox execution is disabled. Reporting no
    // credential makes executeVercel return .unavailable before it reaches the
    // network, so commands only ever run on this host.
    return null;
}""",
     "devbox.zig: remote sandbox execution disabled")

# `fx teams` lists Vercel teams for the signed-in account. There is no account
# in this build, so point it at a closed loopback port: the request fails here
# instead of reaching api.vercel.com.
edit("src/core/auth/login_flow.zig",
     'const teams_endpoint = "https://api.vercel.com/v2/teams";',
     'const teams_endpoint = "http://127.0.0.1:1/v2/teams";',
     "login_flow.zig: teams endpoint disabled")

# `/login` and `fx login` drive an OAuth device flow against this issuer. There
# is no account to reach, so point it at a closed loopback port: typing /login
# fails here rather than opening a Vercel sign-in.
edit("src/core/auth/oauth_session.zig",
     'pub const issuer = "https://vercel.com";',
     'pub const issuer = "http://127.0.0.1:1";',
     "oauth_session.zig: login issuer disabled")

# An upgrade would also overwrite this patched binary with the stock one, so
# point the release CDN at a closed loopback port: it fails immediately and
# locally instead of reaching releases.fx.sh.
edit("src/core/upgrade/upgrade_helpers.zig",
     'pub const cdn_base = "https://releases.fx.sh";',
     'pub const cdn_base = "http://127.0.0.1:1";',
     "upgrade_helpers.zig: release cdn disabled")

print("applied %d edit(s), %d already in place" % (len(applied), len(skipped)))
for label in applied:
    print("  +", label)
for label in skipped:
    print("  =", label)
