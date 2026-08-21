#!/usr/bin/env python3
"""Deterministic security and translation tests; no public network required."""

import importlib.util
import http.client
import http.server
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, relative))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gateway = load("gateway_shim_test", "gateway_shim.py")

    def test_private_model_upstreams_only(self):
        with mock.patch.object(socket, "getaddrinfo", return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.2.3.4", 4000))]):
            self.gateway.validate_upstream_url("http://model.internal:4000/v1")
        with mock.patch.object(socket, "getaddrinfo", return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
            with self.assertRaisesRegex(ValueError, "public model upstream rejected"):
                self.gateway.validate_upstream_url("https://example.com/v1")

    def test_model_off_policy_overrides_stale_global_effort(self):
        previous = self.gateway.MODEL_META
        self.gateway.MODEL_META = {
            "deepseek": {"effort": "off", "max_tokens": 1024},
        }
        try:
            body = self.gateway.build_upstream_body(
                "deepseek", {
                    "prompt": [], "reasoning": "low", "maxOutputTokens": 4096,
                })
        finally:
            self.gateway.MODEL_META = previous
        self.assertNotIn("chat_template_kwargs", body)
        self.assertEqual(body["max_tokens"], 1024)

    def test_prompt_and_tool_stream_translation(self):
        messages = self.gateway.convert_prompt([
            {"role": "system", "content": "one"},
            {"role": "system", "content": "two"},
            {"role": "user", "content": [{"type": "text", "text": "question"}]},
            {"role": "system", "content": "late"},
        ])
        self.assertEqual(messages[0], {"role": "system", "content": "one\n\ntwo"})
        self.assertEqual(messages[-1], {"role": "user", "content": "late"})

        events = []
        bridge = self.gateway.Bridge(events.append)
        bridge.on_tool_delta({
            "index": 0, "id": "call-1",
            "function": {"name": "read_file", "arguments": "{\"path\":"},
        })
        bridge.on_tool_delta({"index": 0, "function": {"arguments": "\"README.md\"}"}})
        bridge.finish_reason = "stop"
        bridge.finish()
        self.assertEqual(events[-1]["finishReason"]["unified"], "tool-calls")

    def test_terminal_unused_empty_fields_become_null(self):
        arguments = json.dumps({
            "action": "exec",
            "session_id": "",
            "cwd": "/project/inniang/sim",
            "command": "pwd",
            "profile": "user",
            "shell": "",
            "backend": "",
            "return_when": "",
            "wait_ceiling_ms": "",
            "dimensions": "",
            "initial_monitors": "",
            "cursor_segment": "",
            "cursor_offset": "",
            "after_event_id": "",
            "acknowledge_event_id": "",
            "max_events": "",
            "write": "",
            "lease": "",
            "monitor": "",
            "task_id": "",
            "workspace_root": "",
            "rows": "",
            "columns": "",
            "signal": "",
            "close_policy": "",
        })
        repaired = json.loads(
            self.gateway.normalize_tool_arguments("terminal", arguments))
        self.assertEqual(repaired["action"], "exec")
        self.assertEqual(repaired["command"], "pwd")
        self.assertEqual(repaired["cwd"], "/project/inniang/sim")
        self.assertEqual(repaired["profile"], "user")
        self.assertEqual(
            [name for name, value in repaired.items() if value is None],
            [name for name in repaired if name not in {
                "action", "command", "cwd", "profile",
            }],
        )

    def test_terminal_normalization_preserves_validation_boundaries(self):
        malformed = '{"action":"exec"'
        self.assertEqual(
            self.gateway.normalize_tool_arguments("terminal", malformed),
            malformed,
        )

        arguments = json.dumps({
            "action": "exec",
            "command": "",
            "cwd": "",
            "session_id": "unexpected",
            "unknown": "",
        })
        repaired = json.loads(
            self.gateway.normalize_tool_arguments("terminal", arguments))
        self.assertEqual(repaired["command"], "")
        self.assertIsNone(repaired["cwd"])
        self.assertEqual(repaired["session_id"], "unexpected")
        self.assertEqual(repaired["unknown"], "")
        self.assertEqual(
            self.gateway.normalize_tool_arguments("read_file", arguments),
            arguments,
        )

    def test_terminal_optional_empty_fields_become_null_for_each_action(self):
        cases = {
            "start": {"command": "", "profile": "", "shell": ""},
            "write": {"session_id": "session-1", "write": "", "lease": ""},
            "inspect": {
                "session_id": "session-1",
                "after_event_id": "",
                "acknowledge_event_id": "",
                "max_events": "",
            },
            "list": {"task_id": "", "workspace_root": "", "backend": ""},
        }
        for action, fields in cases.items():
            with self.subTest(action=action):
                arguments = json.dumps({"action": action, **fields})
                repaired = json.loads(
                    self.gateway.normalize_tool_arguments(
                        "terminal", arguments))
                for name, original in fields.items():
                    if action == "start" and name == "command":
                        self.assertEqual(repaired[name], original)
                    elif original == "":
                        self.assertIsNone(repaired[name])

    def test_terminal_required_empty_fields_remain_invalid(self):
        arguments = json.dumps({
            "action": "resize",
            "session_id": "",
            "rows": "",
            "columns": "",
            "signal": "",
        })
        repaired = json.loads(
            self.gateway.normalize_tool_arguments("terminal", arguments))
        self.assertEqual(repaired["session_id"], "")
        self.assertEqual(repaired["rows"], "")
        self.assertEqual(repaired["columns"], "")
        self.assertIsNone(repaired["signal"])

    def test_tool_stream_applies_terminal_argument_normalization(self):
        events = []
        bridge = self.gateway.Bridge(events.append)
        bridge.on_tool_delta({
            "index": 0,
            "id": "terminal-1",
            "function": {
                "name": "terminal",
                "arguments": (
                    '{"action":"exec","command":"pwd",'
                    '"session_id":"","signal":""}'
                ),
            },
        })
        bridge.finish_reason = "tool_calls"
        bridge.finish()
        call = next(event for event in events if event["type"] == "tool-call")
        self.assertEqual(json.loads(call["input"]), {
            "action": "exec",
            "command": "pwd",
            "session_id": None,
            "signal": None,
        })

    def test_unknown_model_fails_closed(self):
        with mock.patch.object(
                self.gateway, "upstream_model_ids", return_value=["served-model"]):
            with self.assertRaisesRegex(ValueError, "is not served"):
                self.gateway.resolve_model("local/typo-model")

    def test_private_writers_repair_existing_file_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            append_path = os.path.join(directory, "usage.jsonl")
            json_path = os.path.join(directory, "request.json")
            for path in (append_path, json_path):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("old")
                os.chmod(path, 0o644)

            self.gateway._append_private(append_path, "new\n")
            self.gateway._write_private_json(json_path, {"safe": True})

            self.assertEqual(os.stat(append_path).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(json_path).st_mode & 0o777, 0o600)

    def test_downstream_disconnect_closes_upstream_generation(self):
        disconnected = threading.Event()

        class Upstream(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _format, *_args):
                pass

            def do_GET(self):
                body = json.dumps({"data": [{"id": "test-model"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                index = 0
                try:
                    while True:
                        payload = {
                            "choices": [{"delta": {"content": str(index)}}],
                        }
                        self.wfile.write(
                            b"data: " + json.dumps(payload).encode() + b"\n\n")
                        self.wfile.flush()
                        index += 1
                        time.sleep(0.02)
                except (BrokenPipeError, ConnectionResetError):
                    disconnected.set()

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        upstream.daemon_threads = True
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()

        previous = {
            "UPSTREAM": self.gateway.UPSTREAM,
            "CLIENT_TOKEN": self.gateway.CLIENT_TOKEN,
            "PREFIX": self.gateway.PREFIX,
            "USAGE_LOG": self.gateway.USAGE_LOG,
        }
        bridge = None
        connection = None
        try:
            self.gateway.UPSTREAM = "http://127.0.0.1:%d" % upstream.server_port
            self.gateway.CLIENT_TOKEN = "test-client-token"
            self.gateway.PREFIX = "local/"
            self.gateway.USAGE_LOG = ""
            self.gateway._model_cache = {"ids": [], "at": 0.0}

            bridge = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), self.gateway.Handler)
            bridge.daemon_threads = True
            bridge_thread = threading.Thread(target=bridge.serve_forever, daemon=True)
            bridge_thread.start()

            connection = http.client.HTTPConnection(
                "127.0.0.1", bridge.server_port, timeout=3)
            request = json.dumps({"prompt": [], "tools": []})
            connection.request(
                "POST", "/v3/ai/language-model", body=request,
                headers={
                    "Authorization": "Bearer test-client-token",
                    "Content-Type": "application/json",
                    "ai-language-model-id": "local/test-model",
                })
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertTrue(response.read(1))
            connection.close()
            connection = None
            self.assertTrue(
                disconnected.wait(4),
                "upstream generation continued after the client disconnected")
        finally:
            if connection is not None:
                connection.close()
            if bridge is not None:
                bridge.shutdown()
                bridge.server_close()
            upstream.shutdown()
            upstream.server_close()
            for key, value in previous.items():
                setattr(self.gateway, key, value)


class WebPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = load("web_server_test", "mcp/web_server.py")

    def resolved(self, address, port=443):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    def test_public_fetch_policy(self):
        with mock.patch.object(socket, "getaddrinfo", return_value=self.resolved("93.184.216.34")):
            self.web.validate_public_url("https://example.com/docs")

    def test_ssrf_and_url_credentials_are_blocked(self):
        for address in ("127.0.0.1", "10.0.0.1", "169.254.169.254"):
            with self.subTest(address=address), mock.patch.object(
                    socket, "getaddrinfo", return_value=self.resolved(address)):
                with self.assertRaises(ValueError):
                    self.web.validate_public_url("http://internal.test/secret")
        with self.assertRaisesRegex(ValueError, "credentials"):
            self.web.validate_public_url("https://user:pass@example.com/")

    def test_html_conversion_and_tool_catalog(self):
        converted = self.web.html_to_markdown("<h1>Title</h1><p>Hello <b>world</b>.</p>")
        self.assertIn("# Title", converted)
        tools = self.web.handle({"method": "tools/list"})["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["web_search", "web_fetch"])


class ConfigurationTests(unittest.TestCase):
    def test_web_mcp_update_preserves_other_servers_and_is_private(self):
        configure = load("configure_mcp_test", "configure_mcp.py")
        with tempfile.TemporaryDirectory() as home:
            state = os.path.join(home, ".fx")
            os.mkdir(state)
            path = os.path.join(state, "mcp.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"mcp": {"other": {"type": "stdio"}}}, handle)

            self.assertTrue(configure.configure(home))
            self.assertFalse(configure.configure(home))
            with open(path, encoding="utf-8") as handle:
                result = json.load(handle)
            self.assertEqual(result["mcp"]["other"], {"type": "stdio"})
            self.assertTrue(result["mcp"]["web"]["required"])
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
