"""Read Phosphene's local app announcements without starting or loading anything."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from urllib.parse import urlsplit


def phosphene_url(configured: str, directory: str) -> str:
    # Remote endpoints and explicitly pinned URLs must never follow this machine's app.
    if not directory or urlsplit(configured).hostname not in {"127.0.0.1", "localhost", "::1"}:
        return configured
    candidates: list[tuple[str, str]] = []
    for path in Path(directory).expanduser().glob("*.json"):
        try:
            if path.stat().st_size > 65536:
                continue
            rec = json.loads(path.read_text("utf-8"))
            if not isinstance(rec, dict) or rec.get("app") != "phosphene" or rec.get("distribution") != "mac-app":
                continue
            pid, port = rec.get("pid"), rec.get("port")
            if type(pid) is not int or pid <= 0 or type(port) is not int or not 1024 <= port <= 65535:
                continue
            url = str(rec.get("url", ""))
            parsed = urlsplit(url)
            if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port != port
                    or parsed.netloc != f"{parsed.hostname}:{port}" or parsed.path or parsed.query or parsed.fragment):
                continue
            process = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True,
                                     text=True, timeout=2, check=False)
            state = process.stdout.strip()
            if process.returncode != 0 or not state or state.startswith("Z"):
                continue
            candidates.append((str(rec.get("started_at", "")), url))
        except (OSError, ValueError, OverflowError, subprocess.TimeoutExpired):
            continue
    return max(candidates)[1] if candidates else configured
