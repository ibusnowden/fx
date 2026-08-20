#!/usr/bin/env python3
"""Serve the native fx CLI as a terminal in the browser.

The WebAssembly build that fx.sh/try runs cannot be used here: its workspace
adapter is required to be ephemeral, with no git and no filesystem, so it would
never see /project/inniang. This serves the real binary instead — fx runs in a
PTY on this host with the real workspace, and the browser is only a terminal.

Loopback-bound and token-gated: the socket hands out an interactive process, so
it must never be exposed. Reach it from a laptop over an SSH tunnel.
"""

import asyncio
import fcntl
import html
import ipaddress
import json
import os
import pty
import secrets
import shlex
import signal
import socket
import struct
import subprocess
import sys
import termios
import urllib.parse

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

HERE = os.path.dirname(os.path.abspath(__file__))
VENDOR = os.path.join(HERE, "web", "vendor")
LAUNCHER = os.path.join(HERE, "fx-local")

WORKSPACE = os.environ.get("FXWEB_WORKSPACE", "/project/inniang")
HOST = os.environ.get("FXWEB_HOST", "127.0.0.1")
PORT = int(os.environ.get("FXWEB_PORT", "43118"))
TOKEN = os.environ.get("FXWEB_TOKEN") or secrets.token_urlsafe(24)
MODEL_LABEL = os.environ.get("FXWEB_MODEL_LABEL", "configured local model")
MAX_SESSIONS = int(os.environ.get("FXWEB_MAX_SESSIONS", "1"))
MAX_INPUT_BYTES = 64 * 1024

app = FastAPI()
session_lock = asyncio.Lock()
active_sessions = 0

VENDOR_TYPES = {".js": "text/javascript", ".css": "text/css"}


@app.get("/vendor/{name}")
def vendor(name: str):
    if "/" in name or ".." in name:
        return PlainTextResponse("not found", status_code=404)
    path = os.path.join(VENDOR, name)
    if not os.path.isfile(path):
        return PlainTextResponse("not found", status_code=404)
    media = VENDOR_TYPES.get(os.path.splitext(name)[1], "application/octet-stream")
    with open(path, "rb") as handle:
        return Response(handle.read(), media_type=media)


@app.get("/")
def index(t: str = ""):
    if not secrets.compare_digest(t, TOKEN):
        return PlainTextResponse(
            "missing or bad token; open the URL printed by the server",
            status_code=403,
        )
    nonce = secrets.token_urlsafe(18)
    token_json = (json.dumps(TOKEN).replace("<", "\\u003c")
                  .replace(">", "\\u003e").replace("&", "\\u0026"))
    page = PAGE.replace("__TOKEN_JSON__", token_json)
    page = page.replace("__NONCE__", nonce)
    page = page.replace("__WS__", html.escape(WORKSPACE))
    page = page.replace("__MODEL__", html.escape(MODEL_LABEL))
    return HTMLResponse(page, headers={
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'self'; connect-src 'self'; "
            "script-src 'self' 'nonce-%s'; style-src 'self' 'unsafe-inline'" % nonce),
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
    })


def set_winsize(fd, rows, cols):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


@app.websocket("/ws")
async def ws(socket: WebSocket):
    global active_sessions
    if not secrets.compare_digest(socket.query_params.get("t", ""), TOKEN):
        await socket.close(code=4403)
        return
    origin = socket.headers.get("origin")
    host = socket.headers.get("host", "")
    if origin:
        try:
            if urllib.parse.urlsplit(origin).netloc != host:
                await socket.close(code=4403)
                return
        except ValueError:
            await socket.close(code=4403)
            return
    async with session_lock:
        if active_sessions >= MAX_SESSIONS:
            await socket.close(code=4429)
            return
        active_sessions += 1
    await socket.accept()

    master = slave = None
    try:
        master, slave = pty.openpty()
        set_winsize(master, 30, 100)

        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        env.setdefault("COLORTERM", "truecolor")
        # fx writes sessions and settings under HOME; keep the real one.
        args = shlex.split(os.environ.get("FXWEB_ARGS", ""))

        child = subprocess.Popen(
            [LAUNCHER] + args,
            stdin=slave, stdout=slave, stderr=slave,
            cwd=WORKSPACE, env=env, start_new_session=True, close_fds=True,
        )
        os.close(slave)
        slave = None
    except Exception:
        for fd in (master, slave):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        async with session_lock:
            active_sessions -= 1
        await socket.close(code=1011)
        return

    loop = asyncio.get_running_loop()
    queue = asyncio.Queue(maxsize=256)

    def on_readable():
        try:
            data = os.read(master, 65536)
        except OSError:
            data = b""
        if not data:
            loop.remove_reader(master)
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            loop.remove_reader(master)
            try:
                os.killpg(os.getpgid(child.pid), signal.SIGHUP)
            except (OSError, ProcessLookupError):
                pass
            try:
                queue.get_nowait()
                queue.put_nowait(b"")
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                pass
            asyncio.create_task(socket.close(code=1013))

    loop.add_reader(master, on_readable)

    async def to_browser():
        while True:
            data = await queue.get()
            if not data:
                break
            await socket.send_bytes(data)

    pump = asyncio.create_task(to_browser())
    try:
        while True:
            message = await socket.receive()
            if message["type"] == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                if len(message["bytes"]) > MAX_INPUT_BYTES:
                    await socket.close(code=4409)
                    break
                os.write(master, message["bytes"])
            elif message.get("text") is not None:
                text = message["text"]
                if len(text.encode()) > MAX_INPUT_BYTES:
                    await socket.close(code=4409)
                    break
                # Control frames are JSON; everything else is keystrokes.
                if text.startswith('{"resize"'):
                    try:
                        size = json.loads(text)["resize"]
                        rows, cols = int(size["rows"]), int(size["cols"])
                        if not (5 <= rows <= 300 and 20 <= cols <= 500):
                            raise ValueError("terminal size outside safe bounds")
                        set_winsize(master, rows, cols)
                        child.send_signal(signal.SIGWINCH)
                    except Exception:
                        pass
                else:
                    os.write(master, text.encode())
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        try:
            loop.remove_reader(master)
        except Exception:
            pass
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
        if child.poll() is None:
            try:
                os.killpg(os.getpgid(child.pid), signal.SIGHUP)
            except Exception:
                pass
        try:
            await asyncio.to_thread(child.wait, 5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(child.pid), signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
            await asyncio.to_thread(child.wait)
        try:
            os.close(master)
        except OSError:
            pass
        async with session_lock:
            active_sessions -= 1


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>fx · local</title>
<link rel="stylesheet" href="/vendor/xterm.css">
<style>
  :root { --bg: #0a0a0a; --fg: #ededed; --muted: #8f8f8f; --line: #1f1f1f; }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body {
    background: var(--bg); color: var(--fg);
    font: 13px/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    display: flex; flex-direction: column;
  }
  header {
    display: flex; align-items: center; gap: 14px;
    padding: 0 20px; height: 48px; flex: 0 0 auto;
    border-bottom: 1px solid var(--line);
  }
  .mark { font-style: italic; font-weight: 600; letter-spacing: .02em; }
  .meta { color: var(--muted); }
  .meta b { color: var(--fg); font-weight: 500; }
  .status { margin-left: auto; color: var(--muted); }
  .dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%;
         background: #3d3d3d; margin-right: 7px; vertical-align: middle; }
  .dot.on { background: #4ade80; }
  main { flex: 1 1 auto; min-height: 0; padding: 10px 14px; }
  #term { height: 100%; }
</style>
</head>
<body>
<header>
  <span class="mark">fx</span>
  <span class="meta">workspace <b>__WS__</b></span>
  <span class="meta">model <b>__MODEL__</b> · local</span>
  <span class="status"><span class="dot" id="dot"></span><span id="state">connecting</span></span>
</header>
<main><div id="term"></div></main>
<script src="/vendor/xterm.js"></script>
<script src="/vendor/addon-fit.js"></script>
<script nonce="__NONCE__">
  const term = new Terminal({
    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
    fontSize: 13, lineHeight: 1.2, cursorBlink: true, scrollback: 20000,
    theme: { background: '#0a0a0a', foreground: '#ededed', cursor: '#ededed',
             selectionBackground: '#333' },
  });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open(document.getElementById('term'));
  fit.fit();

  const dot = document.getElementById('dot');
  const state = document.getElementById('state');
  const socket = new WebSocket(
    (location.protocol === 'https:' ? 'wss://' : 'ws://') +
    location.host + '/ws?t=' + encodeURIComponent(__TOKEN_JSON__));
  socket.binaryType = 'arraybuffer';

  const sendSize = () => {
    fit.fit();
    if (socket.readyState === 1) {
      socket.send(JSON.stringify({ resize: { rows: term.rows, cols: term.cols } }));
    }
  };

  socket.onopen = () => { dot.classList.add('on'); state.textContent = 'connected'; sendSize(); term.focus(); };
  socket.onmessage = (e) => term.write(new Uint8Array(e.data));
  socket.onclose = () => { dot.classList.remove('on'); state.textContent = 'session ended'; };
  term.onData((d) => { if (socket.readyState === 1) socket.send(d); });
  window.addEventListener('resize', sendSize);
</script>
</body>
</html>
"""


def main():
    import uvicorn
    if not os.path.isdir(WORKSPACE):
        print("workspace does not exist: " + WORKSPACE, file=sys.stderr)
        raise SystemExit(1)
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(HOST, PORT, type=socket.SOCK_STREAM)
        }
    except socket.gaierror as err:
        raise SystemExit("could not resolve FXWEB_HOST: %s" % err)
    if not addresses or not all(ipaddress.ip_address(value).is_loopback for value in addresses):
        raise SystemExit("FXWEB_HOST must resolve only to loopback addresses")
    print("fx web terminal: http://%s:%d/?t=%s" % (HOST, PORT, TOKEN), flush=True)
    print("workspace: " + WORKSPACE, flush=True)
    print("tunnel from a laptop with:  ssh -N -L %d:127.0.0.1:%d %s@%s"
          % (PORT, PORT, os.environ.get("USER", "user"), os.uname().nodename),
          flush=True)
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning", ws_max_size=4 * 1024 * 1024)


if __name__ == "__main__":
    main()
