#!/usr/bin/env python3
"""Start fx in a PTY and assert the startup screen carries no Vercel prompt.

fx only draws its TUI on a real terminal, so this has to allocate a PTY rather
than capture a pipe. Exits non-zero if any sign-in wording appears.
"""

import os
import pty
import re
import select
import signal
import sys
import time

BANNED = ("Welcome to fx", "Sign in with Vercel", "Add an API key",
          "AI Gateway", "vercel.com", "/setup")
SETTLE_SECONDS = 12.0

launcher = sys.argv[1] if len(sys.argv) > 1 else "./fx-local"

pid, master = pty.fork()
if pid == 0:
    os.environ["TERM"] = "xterm-256color"
    os.execv(launcher, [launcher])

captured = bytearray()
deadline = time.time() + SETTLE_SECONDS
while time.time() < deadline:
    ready, _, _ = select.select([master], [], [], 0.4)
    if not ready:
        continue
    try:
        chunk = os.read(master, 65536)
    except OSError:
        break
    if not chunk:
        break
    captured.extend(chunk)

os.kill(pid, signal.SIGTERM)
try:
    os.waitpid(pid, 0)
except ChildProcessError:
    pass

text = captured.decode("utf-8", "replace")
# Strip escape sequences so wording split across styling still matches.
plain = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07", "", text)

found = [phrase for phrase in BANNED if phrase in plain]
if found:
    print("startup screen still shows: " + ", ".join(found))
    print("--- captured ---")
    print(plain[:3000])
    raise SystemExit(1)

if not plain.strip():
    print("fx produced no output on the PTY")
    raise SystemExit(1)

print("startup clean (%d bytes captured)" % len(plain))
