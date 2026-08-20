#!/usr/bin/env python3
"""Install this checkout's local web MCP entry without touching other entries."""

import json
import os
import tempfile


HERE = os.path.dirname(os.path.abspath(__file__))


def configure(home=None):
    home = os.path.abspath(home or os.path.expanduser("~"))
    state_dir = os.path.join(home, ".fx")
    path = os.path.join(state_dir, "mcp.json")
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    os.chmod(state_dir, 0o700)

    try:
        with open(path, encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError) as err:
        raise SystemExit("cannot safely update %s: %s" % (path, err)) from err

    if not isinstance(config, dict):
        raise SystemExit("cannot safely update %s: top level is not an object" % path)
    servers = config.setdefault("mcp", {})
    if not isinstance(servers, dict):
        raise SystemExit("cannot safely update %s: mcp is not an object" % path)

    expected = {
        "type": "stdio",
        "command": ["python3", os.path.join(HERE, "mcp", "web_server.py")],
        "enabled": True,
        "required": True,
    }
    if servers.get("web") == expected:
        os.chmod(path, 0o600)
        return False

    servers["web"] = expected
    fd, temporary = tempfile.mkstemp(prefix=".mcp.json.", dir=state_dir)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return True


if __name__ == "__main__":
    configure()
