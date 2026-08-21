#!/usr/bin/env python3
"""Authenticated loopback bridge between fx and our self-hosted model router.

fx talks to Vercel AI Gateway, not to an OpenAI-compatible endpoint: it POSTs
an AI-SDK LanguageModel v4 request to /v3/ai/language-model and reads back
AI-SDK SSE events. It will only honour FX_GATEWAY_BASE_URL / FX_GATEWAY_CHAT_URL
when they point at loopback HTTP (client.zig: isLoopbackHttpUrl), so the bridge
listens on 127.0.0.1 and translates in both directions:

    POST /v3/ai/language-model    ->  POST {upstream}/chat/completions
    GET  /coding-agent/v1/models  ->  GET  {upstream}/models
    GET  /coding-agent/v1/credits ->  synthesised locally

Model prompts stay on loopback or explicitly admitted private infrastructure;
ai-gateway.vercel.sh is never contacted. Public web access is a separate,
permissioned MCP capability and never passes through this bridge.
"""

import hmac
import http.client
import ipaddress
import json
import os
import queue
import select
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = os.environ.get("FXGW_UPSTREAM", "http://127.0.0.1:8012/v1").rstrip("/")
UPSTREAM_KEY = os.environ.get("FXGW_UPSTREAM_KEY", "")
HOST = os.environ.get("FXGW_HOST", "127.0.0.1")
PORT = int(os.environ.get("FXGW_PORT", "43117"))
CLIENT_TOKEN = os.environ.get("FXGW_CLIENT_TOKEN", "")
ALLOW_PUBLIC_UPSTREAM = os.environ.get("FXGW_ALLOW_PUBLIC_UPSTREAM", "") == "1"
MAX_REQUEST_BYTES = 32 * 1024 * 1024
BRIDGE_VERSION = 4
# fx model ids are provider-qualified ("zai/glm-5.2"). We advertise the vLLM
# model under this prefix and strip it back off before calling upstream.
PREFIX = os.environ.get("FXGW_MODEL_PREFIX", "local/")
# The Qwen3.8 chat template defaults to reasoning_effort=xhigh, which eats the
# whole output budget on tool-loop turns. Only chat_template_kwargs is honoured;
# a top-level reasoning_effort is silently ignored.
DEFAULT_EFFORT = os.environ.get("FXGW_REASONING_EFFORT", "low")
REASONING_EFFORTS = ("off", "low", "medium", "high", "xhigh")
if DEFAULT_EFFORT not in REASONING_EFFORTS:
    raise SystemExit("FXGW_REASONING_EFFORT has an unsupported value")
# Per-model overrides, JSON keyed by the UPSTREAM model id (no PREFIX):
#
#   {"deepseek-v4-flash": {"context_window": 491520, "max_tokens": 32768,
#                          "effort": "off", "input": ["text"]}}
#
# Two things need this once the upstream is the LiteLLM router rather than one
# vLLM server. (1) Capacities: vLLM's /v1/models reports max_model_len, but
# LiteLLM's and llama.cpp's do not, so a router-fronted model would reach fx
# with no context window at all and fx would fall back to its own default.
# (2) Effort: DEFAULT_EFFORT exists for one model's template bug and must not
# leak onto the others -- "off" suppresses chat_template_kwargs entirely and
# leaves the server's own default in place.
try:
    MODEL_META = json.loads(os.environ.get("FXGW_MODEL_META") or "{}")
except ValueError as err:
    raise SystemExit("FXGW_MODEL_META is not valid JSON: %s" % err)
if not isinstance(MODEL_META, dict):
    raise SystemExit("FXGW_MODEL_META must be a JSON object")
for _model_id, _model_meta in MODEL_META.items():
    if not isinstance(_model_id, str) or not isinstance(_model_meta, dict):
        raise SystemExit("FXGW_MODEL_META entries must map model names to objects")
    for _capacity in ("context_window", "max_tokens"):
        if _capacity in _model_meta and (
                not isinstance(_model_meta[_capacity], int)
                or isinstance(_model_meta[_capacity], bool)
                or _model_meta[_capacity] <= 0):
            raise SystemExit(
                "FXGW_MODEL_META %s.%s must be a positive integer"
                % (_model_id, _capacity))
    if "effort" in _model_meta and _model_meta["effort"] not in REASONING_EFFORTS:
        raise SystemExit(
            "FXGW_MODEL_META %s.effort has an unsupported value" % _model_id)
VERBOSE = os.environ.get("FXGW_VERBOSE", "") not in ("", "0")
# Set to a path to capture the last translated turn for debugging.
DUMP = os.environ.get("FXGW_DUMP", "")
PIDFILE = os.environ.get("FXGW_PIDFILE", "")
# Real per-turn token counts, straight from vLLM. fx's own ledger cannot be
# used: it reconciles against Vercel's generation/billing API, so every local
# turn lands in ~/.fx/usage.jsonl as an "incomplete" incident with no tokens.
USAGE_LOG = os.environ.get(
    "FXGW_USAGE_LOG", os.path.expanduser("~/.fx/local-usage.jsonl"))

# fx's ProviderFinishReason.parse_unified accepts exactly these.
FINISH = {
    "stop": "stop",
    "length": "length",
    "tool_calls": "tool-calls",
    "content_filter": "content-filter",
    "function_call": "tool-calls",
}


def log(*a):
    if VERBOSE:
        print("[fxgw]", *a, file=sys.stderr, flush=True)


_PRIVATE_V4 = tuple(ipaddress.ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
_PRIVATE_V6 = ipaddress.ip_network("fc00::/7")


def _private_or_loopback(address):
    ip = ipaddress.ip_address(address)
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in network for network in _PRIVATE_V4)
    return ip in _PRIVATE_V6


def validate_upstream_url(url):
    """Reject public model endpoints so prompts and the local key stay private."""
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError as err:
        raise ValueError("invalid upstream URL: %s" % err) from err
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("upstream must be an absolute http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("upstream URL must not contain credentials")
    if ALLOW_PUBLIC_UPSTREAM:
        return
    try:
        resolved = {
            item[4][0]
            for item in socket.getaddrinfo(
                parsed.hostname, port or (443 if parsed.scheme == "https" else 80),
                type=socket.SOCK_STREAM)
        }
    except socket.gaierror as err:
        raise ValueError("could not resolve upstream host %s: %s" % (parsed.hostname, err)) from err
    if not resolved or not all(_private_or_loopback(address) for address in resolved):
        raise ValueError(
            "public model upstream rejected: %s (set FXGW_ALLOW_PUBLIC_UPSTREAM=1 only for an intentional exception)"
            % parsed.hostname)


class PrivateRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_upstream_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _check_private_peer(connection):
    if ALLOW_PUBLIC_UPSTREAM:
        return
    address = connection.sock.getpeername()[0]
    if not _private_or_loopback(address):
        connection.close()
        raise OSError("model upstream connected to a public address: %s" % address)


class PrivateHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        _check_private_peer(self)


class PrivateHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        _check_private_peer(self)


class PrivateHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(PrivateHTTPConnection, req)


class PrivateHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(
            PrivateHTTPSConnection, req, context=self._context)


UPSTREAM_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    PrivateHTTPHandler(), PrivateHTTPSHandler(), PrivateRedirectHandler())


def upstream_request(path, body=None, timeout=None):
    req = urllib.request.Request(UPSTREAM + path)
    if UPSTREAM_KEY:
        req.add_header("Authorization", "Bearer " + UPSTREAM_KEY)
    if body is not None:
        req.add_header("Content-Type", "application/json")
        req.data = json.dumps(body).encode()
    return UPSTREAM_OPENER.open(req, timeout=timeout)


# --------------------------------------------------------------------------
# request translation: AI-SDK LanguageModel v4  ->  OpenAI chat completions
# --------------------------------------------------------------------------

def _text_of(parts):
    """Join the text parts of a content array, dropping what Qwen can't take."""
    if isinstance(parts, str):
        return parts
    out = []
    for part in parts or []:
        if isinstance(part, dict) and part.get("type") == "text":
            out.append(part.get("text") or "")
    return "".join(out)


def convert_prompt(prompt):
    """fx `prompt` entries -> OpenAI `messages`.

    A tool role carries one tool-result part per message in fx's writer, but the
    spec allows several, so each becomes its own OpenAI tool message.

    fx opens a turn with several system messages (instructions, project
    context, skills, ...) and appends more mid-conversation, but the Qwen chat
    template accepts exactly one, at the front: anything else comes back as
    "System message must be at the beginning." So the leading run is merged
    into a single system message, and any later one is delivered as a user
    turn, which the model follows just as well.
    """
    messages = []
    system_parts = []
    leading = True
    for entry in prompt or []:
        role = entry.get("role")
        content = entry.get("content")
        if role != "system":
            leading = False

        if role == "system":
            text = _text_of(content)
            if leading:
                if text:
                    system_parts.append(text)
            else:
                messages.append({"role": "user", "content": text})

        elif role == "user":
            messages.append({"role": "user", "content": _text_of(content)})

        elif role == "assistant":
            calls = []
            for part in content or []:
                if isinstance(part, dict) and part.get("type") == "tool-call":
                    raw = part.get("input")
                    args = raw if isinstance(raw, str) else json.dumps(raw or {})
                    calls.append({
                        "id": part.get("toolCallId") or "",
                        "type": "function",
                        "function": {
                            "name": part.get("toolName") or "",
                            "arguments": args,
                        },
                    })
            msg = {"role": "assistant", "content": _text_of(content)}
            if calls:
                msg["tool_calls"] = calls
            messages.append(msg)

        elif role == "tool":
            for part in content or []:
                if not isinstance(part, dict) or part.get("type") != "tool-result":
                    continue
                output = part.get("output") or {}
                if isinstance(output, dict):
                    value = output.get("value")
                    if not isinstance(value, str):
                        value = json.dumps(value) if value is not None else ""
                else:
                    value = str(output)
                messages.append({
                    "role": "tool",
                    "tool_call_id": part.get("toolCallId") or "",
                    "content": value,
                })

    if system_parts:
        messages.insert(0, {"role": "system", "content": "\n\n".join(system_parts)})
    return messages


def convert_tools(tools):
    out = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        # Gateway-provider tools (web search) have no local equivalent.
        if tool.get("type") not in (None, "function"):
            continue
        out.append({
            "type": "function",
            "function": {
                "name": tool.get("name") or "",
                "description": tool.get("description") or "",
                "parameters": tool.get("inputSchema") or {"type": "object"},
            },
        })
    return out


def convert_tool_choice(choice):
    if not isinstance(choice, dict):
        return None
    kind = choice.get("type")
    if kind in ("auto", "none", "required"):
        return kind
    if kind == "tool":
        return {"type": "function", "function": {"name": choice.get("toolName") or ""}}
    return None


TERMINAL_ACTION_FIELDS = {
    "exec": frozenset(("action", "command", "cwd", "profile")),
    "start": frozenset((
        "action", "cwd", "command", "profile", "shell", "backend",
        "return_when", "wait_ceiling_ms", "dimensions", "initial_monitors",
    )),
    "read": frozenset((
        "action", "session_id", "cursor_segment", "cursor_offset",
    )),
    "screen": frozenset(("action", "session_id")),
    "write": frozenset(("action", "session_id", "write", "lease")),
    "wait": frozenset((
        "action", "session_id", "return_when", "wait_ceiling_ms",
    )),
    "monitor": frozenset(("action", "session_id", "monitor")),
    "inspect": frozenset((
        "action", "session_id", "after_event_id", "acknowledge_event_id",
        "max_events",
    )),
    "list": frozenset(("action", "task_id", "workspace_root", "backend")),
    "resize": frozenset((
        "action", "session_id", "rows", "columns",
    )),
    "signal": frozenset(("action", "session_id", "signal")),
    "close": frozenset(("action", "session_id", "close_policy")),
}
TERMINAL_ACTION_REQUIRED_FIELDS = {
    "exec": frozenset(("action", "command")),
    "start": frozenset(("action",)),
    "read": frozenset(("action", "session_id", "cursor_segment")),
    "screen": frozenset(("action", "session_id")),
    "write": frozenset(("action", "session_id")),
    "wait": frozenset((
        "action", "session_id", "return_when", "wait_ceiling_ms",
    )),
    "monitor": frozenset(("action", "session_id", "monitor")),
    "inspect": frozenset(("action", "session_id")),
    "list": frozenset(("action",)),
    "resize": frozenset(("action", "session_id", "rows", "columns")),
    "signal": frozenset(("action", "session_id", "signal")),
    "close": frozenset(("action", "session_id", "close_policy")),
}
TERMINAL_FIELDS = frozenset().union(*TERMINAL_ACTION_FIELDS.values())


def normalize_tool_arguments(name, arguments):
    """Repair Qwen's empty-string sentinel for unused terminal fields.

    fx advertises one provider-compatible terminal object whose action-specific
    fields are all required and nullable. Under a large agent context Qwen can
    materialize every unused field as ``""`` instead of JSON ``null``. Only
    forbidden fields and allowed-but-optional fields are repaired. Required
    fields, the intentionally meaningful empty command, unknown fields, and
    non-empty invalid values stay intact so fx remains the authority that
    validates or rejects them.
    """
    if name != "terminal" or not isinstance(arguments, str):
        return arguments
    try:
        value = json.loads(arguments)
    except (TypeError, ValueError):
        return arguments
    if not isinstance(value, dict):
        return arguments
    allowed = TERMINAL_ACTION_FIELDS.get(value.get("action"))
    if allowed is None:
        return arguments
    required = TERMINAL_ACTION_REQUIRED_FIELDS[value["action"]]

    changed = False
    for field in TERMINAL_FIELDS - {"action", "command"}:
        if value.get(field) != "":
            continue
        if field in allowed and field in required:
            continue
        value[field] = None
        changed = True
    if not changed:
        return arguments
    return json.dumps(value, separators=(",", ":"))


def build_upstream_body(model, req):
    meta = MODEL_META.get(model) or {}
    output_cap = meta.get("max_tokens", 32768)
    body = {
        "model": model,
        "messages": convert_prompt(req.get("prompt")),
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": output_cap,
    }

    tools = convert_tools(req.get("tools"))
    if tools:
        body["tools"] = tools
        choice = convert_tool_choice(req.get("toolChoice"))
        if choice is not None:
            body["tool_choice"] = choice

    requested_tokens = req.get("maxOutputTokens")
    if (isinstance(requested_tokens, int)
            and not isinstance(requested_tokens, bool)
            and requested_tokens > 0):
        body["max_tokens"] = min(requested_tokens, output_cap)

    fmt = req.get("responseFormat")
    if isinstance(fmt, dict) and fmt.get("type") == "json" and fmt.get("schema"):
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": fmt.get("name") or "response",
                "schema": fmt["schema"],
            },
        }

    meta_effort = meta.get("effort")
    effort = req.get("reasoning")
    # "off" is an authoritative per-model policy, not merely a default. Some
    # templates do not accept reasoning_effort at all, even when Fx has a stale
    # global effort setting from a different model.
    if meta_effort == "off":
        effort = "off"
    elif not isinstance(effort, str) or effort in ("", "auto"):
        effort = meta_effort or DEFAULT_EFFORT
    if effort not in REASONING_EFFORTS:
        raise ValueError("unsupported reasoning effort: %r" % effort)
    if effort != "off":
        body["chat_template_kwargs"] = {"reasoning_effort": effort}

    return body


# --------------------------------------------------------------------------
# response translation: OpenAI SSE  ->  AI-SDK SSE
# --------------------------------------------------------------------------

class ToolAccumulator:
    """One streamed tool call, keyed by the upstream delta index."""

    def __init__(self, index):
        self.index = index
        self.id = ""
        self.name = ""
        self.args = ""
        self.started = False


class Bridge:
    """Streams one turn, emitting AI-SDK events through `emit`."""

    def __init__(self, emit):
        self.emit = emit
        self.text_open = False
        self.reasoning_open = False
        self.tools = {}
        self.finish_reason = None
        self.usage = None

    def _close_text(self):
        if self.text_open:
            self.emit({"type": "text-end", "id": "0"})
            self.text_open = False

    def _close_reasoning(self):
        if self.reasoning_open:
            self.emit({"type": "reasoning-end", "id": "r0"})
            self.reasoning_open = False

    def on_reasoning(self, delta):
        self._close_text()
        if not self.reasoning_open:
            self.emit({"type": "reasoning-start", "id": "r0"})
            self.reasoning_open = True
        self.emit({"type": "reasoning-delta", "id": "r0", "delta": delta})

    def on_text(self, delta):
        self._close_reasoning()
        if not self.text_open:
            self.emit({"type": "text-start", "id": "0"})
            self.text_open = True
        self.emit({"type": "text-delta", "id": "0", "delta": delta})

    def on_tool_delta(self, call):
        index = call.get("index", 0)
        acc = self.tools.get(index)
        if acc is None:
            acc = ToolAccumulator(index)
            self.tools[index] = acc

        if call.get("id"):
            acc.id = call["id"]
        fn = call.get("function") or {}
        if fn.get("name"):
            acc.name = fn["name"]

        # fx keys streamed input on the tool call id, so it cannot open the
        # record until both id and name have arrived.
        if not acc.started and acc.id and acc.name:
            self._close_reasoning()
            self._close_text()
            self.emit({"type": "tool-input-start", "id": acc.id, "toolName": acc.name})
            acc.started = True
            if acc.args:
                self.emit({"type": "tool-input-delta", "id": acc.id, "delta": acc.args})

        chunk = fn.get("arguments")
        if chunk:
            acc.args += chunk
            if acc.started:
                self.emit({"type": "tool-input-delta", "id": acc.id, "delta": chunk})

    def on_usage(self, usage):
        if isinstance(usage, dict):
            self.usage = usage

    def finish(self):
        self._close_reasoning()
        self._close_text()

        for acc in sorted(self.tools.values(), key=lambda a: a.index):
            if not acc.id or not acc.name:
                log("dropping incomplete tool call", acc.index, acc.id, acc.name)
                continue
            if acc.started:
                self.emit({"type": "tool-input-end", "id": acc.id})
            tool_input = normalize_tool_arguments(acc.name, acc.args or "{}")
            self.emit({
                "type": "tool-call",
                "toolCallId": acc.id,
                "toolName": acc.name,
                # fx accepts the final input as a JSON string or an object.
                "input": tool_input,
            })

        reason = FINISH.get(self.finish_reason or "", "other")
        if self.tools and reason == "stop":
            reason = "tool-calls"

        event = {"type": "finish", "finishReason": {"unified": reason}}
        if self.usage:
            prompt_tokens = self.usage.get("prompt_tokens")
            completion_tokens = self.usage.get("completion_tokens")
            tokens = {}
            if isinstance(prompt_tokens, int):
                tokens["inputTokens"] = {"total": prompt_tokens}
            if isinstance(completion_tokens, int):
                tokens["outputTokens"] = {"total": completion_tokens}
            if tokens:
                event["usage"] = tokens
        self.emit(event)


def _append_private(path, line):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "a") as handle:
        handle.write(line)


def _write_private_json(path, value):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(value, handle, indent=2)


def record_usage(model, usage, started):
    """Append one turn's real token counts. Never invents numbers.

    A turn with no usage block from upstream is skipped rather than logged as
    zero, so the heatmap only ever reflects generation that actually happened.
    """
    if not USAGE_LOG or not isinstance(usage, dict):
        return
    prompt_tokens = usage.get("prompt_tokens")
    completion_tokens = usage.get("completion_tokens")
    if not isinstance(prompt_tokens, int) and not isinstance(completion_tokens, int):
        return

    record = {
        "ts_ms": int(started * 1000),
        "ms": int((time.time() - started) * 1000),
        "model": model,
        "input": prompt_tokens if isinstance(prompt_tokens, int) else 0,
        "output": completion_tokens if isinstance(completion_tokens, int) else 0,
    }
    cached = usage.get("prompt_tokens_details") or {}
    if isinstance(cached, dict) and isinstance(cached.get("cached_tokens"), int):
        record["cached"] = cached["cached_tokens"]

    try:
        _append_private(USAGE_LOG, json.dumps(record) + "\n")
    except OSError as err:
        log("could not write usage log:", err)


def pump(response, bridge, cancelled=None):
    """Read the upstream SSE stream and drive the bridge."""
    for raw in response:
        if cancelled is not None and cancelled.is_set():
            return
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            chunk = json.loads(payload)
        except json.JSONDecodeError:
            log("skipping unparseable upstream chunk")
            continue

        bridge.on_usage(chunk.get("usage"))

        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            # vLLM exposes thinking as reasoning_content; 0.19 renamed it to
            # reasoning for some templates, so accept both.
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if reasoning:
                bridge.on_reasoning(reasoning)
            if delta.get("content"):
                bridge.on_text(delta["content"])
            for call in delta.get("tool_calls") or []:
                bridge.on_tool_delta(call)
            if choice.get("finish_reason"):
                bridge.finish_reason = choice["finish_reason"]


# --------------------------------------------------------------------------
# model catalog
# --------------------------------------------------------------------------

_model_cache = {"ids": [], "at": 0.0}


def upstream_model_ids():
    """Served model ids, cached briefly (the set changes only on relaunch)."""
    if _model_cache["ids"] and time.time() - _model_cache["at"] < 300:
        return _model_cache["ids"]
    with upstream_request("/models", timeout=30) as response:
        listing = json.load(response)
    ids = [m["id"] for m in listing.get("data") or [] if m.get("id")]
    _model_cache.update(ids=ids, at=time.time())
    return ids


def resolve_model(requested):
    """Map an fx model id onto a served one.

    Unknown IDs fail closed. The local build patches its automatic reviewer to
    a served model, so silently substituting the router's first model would only
    hide configuration mistakes and make model selection misleading.
    """
    name = requested[len(PREFIX):] if requested.startswith(PREFIX) else requested
    try:
        ids = upstream_model_ids()
    except Exception as err:
        log("model list unavailable, passing %r through: %s" % (name, err))
        return name
    if name in ids:
        return name
    if not ids:
        return name
    raise ValueError("model %r is not served (available: %s)" % (requested, ", ".join(ids)))


def build_catalog():
    """Project the upstream /v1/models listing into the catalog shape fx parses.

    Only vLLM discloses max_model_len here; LiteLLM and llama.cpp report ids
    and little else, so FXGW_MODEL_META supplies the capacities for those and
    wins over anything the listing did carry.
    """
    with upstream_request("/models", timeout=30) as response:
        listing = json.load(response)

    entries = []
    for model in listing.get("data") or []:
        model_id = model.get("id")
        if not model_id:
            continue
        meta = MODEL_META.get(model_id) or {}
        context = meta.get("context_window", model.get("max_model_len"))
        entry = {
            "id": PREFIX + model_id,
            "type": "language",
            "released": int(model.get("created") or 0),
            "tags": ["tool-use", "reasoning"],
            "pricing": {},
        }
        if meta.get("effort") != "off":
            entry["reasoning_options"] = [{
                "type": "effort",
                "values": meta.get("reasoning_efforts", ["low", "medium", "high", "xhigh"]),
            }]
        if isinstance(context, int):
            entry["context_window"] = context
            # Leave room for the prompt; fx uses this as the output cap.
            entry["max_tokens"] = min(meta.get("max_tokens", 32768), context)
        entries.append(entry)
    return {"data": entries}


# --------------------------------------------------------------------------
# HTTP surface
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "fxgw/1.0"

    def log_message(self, fmt, *args):
        log(self.address_string(), fmt % args)

    # -- helpers ---------------------------------------------------------

    def _json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _open_sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

    def _chunk(self, data):
        self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
        self.wfile.flush()

    def _emit(self, event):
        self._chunk(b"data: " + json.dumps(event).encode() + b"\n\n")

    def _end_chunks(self):
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _authorized(self):
        supplied = self.headers.get("Authorization", "")
        expected = "Bearer " + CLIENT_TOKEN
        return bool(CLIENT_TOKEN) and hmac.compare_digest(supplied, expected)

    def _require_auth(self):
        if self._authorized():
            return True
        self._json(401, {"error": {"message": "missing or invalid local bridge token"}})
        return False

    def _client_disconnected(self):
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            return True

    # -- routes ----------------------------------------------------------

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/coding-agent/v1/models":
            if not self._require_auth():
                return
            try:
                self._json(200, build_catalog())
            except Exception as err:  # upstream down, bad key, ...
                log("catalog failed:", err)
                self._json(502, {"error": {"message": "upstream model list failed: %s" % err}})
        elif path == "/coding-agent/v1/credits":
            if not self._require_auth():
                return
            # No metering locally; report an unlimited local balance.
            self._json(200, {"balance": "0", "used": "0", "plan": "local"})
        elif path == "/healthz":
            self._json(200, {
                "ok": True,
                "upstream": UPSTREAM,
                "auth_required": True,
                "bridge_version": BRIDGE_VERSION,
            })
        else:
            self._json(404, {"error": {"message": "unsupported path " + path}})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/v3/ai/language-model":
            self._json(404, {"error": {"message": "unsupported path " + path}})
            return

        if not self._require_auth():
            return

        if "Content-Length" not in self.headers:
            self._json(411, {"error": {"message": "Content-Length is required"}})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._json(400, {"error": {"message": "invalid Content-Length"}})
            return
        if length < 0 or length > MAX_REQUEST_BYTES:
            self._json(413, {"error": {"message": "request body too large"}})
            return
        try:
            request = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as err:
            self._json(400, {"error": {"message": "invalid request json: %s" % err}})
            return

        try:
            model = resolve_model(self.headers.get("ai-language-model-id") or "")
        except ValueError as err:
            self._json(400, {"error": {"message": str(err)}})
            return

        try:
            body = build_upstream_body(model, request)
        except (TypeError, ValueError) as err:
            self._json(400, {"error": {"message": "invalid model request: %s" % err}})
            return
        log("turn model=%s messages=%d tools=%d roles=%s" % (
            model, len(body["messages"]), len(body.get("tools") or []),
            ",".join(m["role"] for m in body["messages"])))
        if DUMP:
            _write_private_json(DUMP, {"fx": request, "upstream": body})

        started = time.time()
        try:
            response = upstream_request("/chat/completions", body, timeout=1800)
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:2000]
            log("upstream rejected the turn:", err.code, detail)
            self._json(err.code, {"error": {"message": detail or str(err)}})
            return
        except Exception as err:
            log("upstream unreachable:", err)
            self._json(502, {"error": {"message": "upstream unreachable: %s" % err}})
            return

        self._open_sse()
        cancelled = threading.Event()
        events = queue.Queue(maxsize=1024)

        def enqueue(event):
            while not cancelled.is_set():
                try:
                    events.put(event, timeout=0.25)
                    return
                except queue.Full:
                    continue

        bridge = Bridge(enqueue)
        worker_error = []

        def run_upstream():
            try:
                with response:
                    pump(response, bridge, cancelled)
                if not cancelled.is_set():
                    bridge.finish()
            except Exception as err:
                if not cancelled.is_set():
                    worker_error.append(err)
            finally:
                # Never strand this daemon thread behind a full queue after
                # the downstream client has gone away.
                while not cancelled.is_set():
                    try:
                        events.put(None, timeout=0.25)
                        break
                    except queue.Full:
                        continue

        worker = threading.Thread(target=run_upstream, name="fxgw-upstream", daemon=True)
        worker.start()
        try:
            self._emit({"type": "start"})
            while True:
                if self._client_disconnected():
                    cancelled.set()
                    response.close()
                    log("client went away; cancelled upstream stream")
                    worker.join(timeout=2)
                    return
                try:
                    event = events.get(timeout=0.25)
                except queue.Empty:
                    continue
                if event is None:
                    break
                self._emit(event)
            if worker_error:
                raise worker_error[0]
            record_usage(model, bridge.usage, started)
        except (BrokenPipeError, ConnectionResetError):
            cancelled.set()
            response.close()
            worker.join(timeout=2)
            log("client went away mid-stream")
            return
        except Exception as err:
            log("stream failed:", err)
            try:
                self._emit({"type": "error", "error": {"message": str(err)}})
                self._emit({"type": "finish", "finishReason": {"unified": "error"}})
            except OSError:
                return
        try:
            self._end_chunks()
        except OSError:
            pass


def main():
    try:
        validate_upstream_url(UPSTREAM)
    except ValueError as err:
        raise SystemExit("unsafe FXGW_UPSTREAM: %s" % err)
    try:
        bind_addresses = {
            item[4][0]
            for item in socket.getaddrinfo(HOST, PORT, type=socket.SOCK_STREAM)
        }
        if not bind_addresses or not all(
                ipaddress.ip_address(address).is_loopback for address in bind_addresses):
            raise ValueError("bridge host must resolve only to loopback")
    except (ValueError, socket.gaierror) as err:
        raise SystemExit("unsafe FXGW_HOST: %s" % err)
    if not CLIENT_TOKEN:
        raise SystemExit("FXGW_CLIENT_TOKEN is required")
    if not UPSTREAM_KEY:
        print("warning: FXGW_UPSTREAM_KEY is unset; upstream will likely 401",
              file=sys.stderr)
    # A pidfile rather than pkill -f: the pattern would also match the shell
    # that runs the kill, which takes the caller down with it.
    if PIDFILE:
        fd = os.open(PIDFILE, os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(str(os.getpid()))
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print("fx gateway bridge on http://%s:%d -> %s" % (HOST, PORT, UPSTREAM),
          file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
