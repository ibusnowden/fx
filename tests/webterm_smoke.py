#!/usr/bin/env python3
"""Drive the web terminal end to end: connect, run a turn, read the answer.

Proves the browser path reaches the same fx binary and the same local model,
in the real workspace -- not the ephemeral WASM sandbox.
"""

import asyncio
import json
import re
import sys

import websockets

URL = sys.argv[1] if len(sys.argv) > 1 else "ws://127.0.0.1:43118/ws?t=testtoken"
PROMPT = "Reply with exactly: WEB OK"


async def main():
    async with websockets.connect(URL, max_size=8 * 1024 * 1024) as socket:
        await socket.send(json.dumps({"resize": {"rows": 40, "cols": 120}}))

        screen = bytearray()

        async def drain(seconds):
            try:
                async with asyncio.timeout(seconds):
                    while True:
                        frame = await socket.recv()
                        if isinstance(frame, str):
                            frame = frame.encode()
                        screen.extend(frame)
            except (TimeoutError, asyncio.TimeoutError):
                pass

        # Let fx paint its startup frame before typing into it.
        await drain(20)
        started = len(screen)
        if started == 0:
            print("no output from the PTY")
            return 1

        await socket.send(PROMPT)
        await asyncio.sleep(1.0)
        await socket.send("\r")
        await drain(180)

    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][0-9A-B]",
                  "", screen.decode("utf-8", "replace"))
    if "WEB OK" not in text:
        print("model answer not seen in the terminal stream")
        print(text[-2500:])
        return 1

    banned = [p for p in ("Sign in with Vercel", "Welcome to fx") if p in text]
    if banned:
        print("web terminal shows: " + ", ".join(banned))
        return 1

    print("web terminal ok (%d bytes, workspace prompt answered)" % len(text))
    return 0


raise SystemExit(asyncio.run(main()))
