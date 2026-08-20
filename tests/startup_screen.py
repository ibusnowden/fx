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
import fcntl
import struct
import sys
import termios
import time

BANNED = ("Welcome to fx", "Sign in with Vercel", "Add an API key",
          "AI Gateway", "vercel.com", "/setup", "Traceback",
          "UnableToReadTerminalSize", "bridge did not come up",
          "obsolete unauthenticated build", "No local fx build")
SETTLE_SECONDS = 12.0

launcher = sys.argv[1] if len(sys.argv) > 1 else "./fx-local"

pid, master = pty.fork()
if pid == 0:
    os.environ["TERM"] = "xterm-256color"
    os.execv(launcher, [launcher])

# A bare PTY starts with a 0x0 window. Fx correctly treats that as an error, so
# give the test terminal a real size before waiting for the first frame.
fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
captured = bytearray()
deadline = time.time() + SETTLE_SECONDS
exited = False
exit_status = None
while time.time() < deadline:
    done, status = os.waitpid(pid, os.WNOHANG)
    if done == pid:
        exited = True
        exit_status = status
        break
    ready, _, _ = select.select([master], [], [], 0.4)
    if not ready:
        continue
    try:
        chunk = os.read(master, 65536)
    except OSError:
        exited = True
        break
    if not chunk:
        exited = True
        break
    captured.extend(chunk)
    # Minimal terminal replies used by fx's startup capability probes.
    if b"\x1b]11;?" in chunk:
        os.write(master, b"\x1b]11;rgb:0000/0000/0000\x1b\\")
    if b"\x1b[6n" in chunk:
        os.write(master, b"\x1b[1;1R")

if not exited:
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

if exited:
    print("fx exited before drawing a stable startup screen (status %s)" % exit_status)
    print("--- captured ---")
    print(plain[:3000])
    raise SystemExit(1)

if not plain.strip():
    print("fx produced no output on the PTY")
    raise SystemExit(1)

if "\x1b[" not in text:
    print("fx produced text but did not draw a terminal frame")
    print(plain[:3000])
    raise SystemExit(1)

if "Run /help for commands" not in plain:
    print("fx did not reach the ready startup screen")
    print("--- captured ---")
    print(plain[:3000])
    raise SystemExit(1)

print("startup clean (%d bytes captured)" % len(plain))
