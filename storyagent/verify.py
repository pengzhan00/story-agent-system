"""After an update and a restart: is the code that is *running* the commit that is checked out, and does the
operator's configuration still add up?

``storyagent update verify`` runs this. It exists because three failures during past upgrades looked healthy from
every other angle:

1. a service that was said to be restarted still ran yesterday's code (the worker had been up for hours before the
   commit on disk was written) — nothing in the update flow compared a process' start time with the commit;
2. a model block in ``<home>/config/models.toml`` was missing a key the shipped example has (``rating``), which
   silently turned every picture of a restricted model into general material;
3. an expired lease left a job in ``running`` for hours with nobody watching.

The checks are read-only. Findings carry a level: ``ok``, ``warn`` (worth a look, not a failure) or ``fail``.
"""
from __future__ import annotations

import tomllib
import urllib.error
import urllib.request
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from storyagent.config import Settings
from storyagent.db import Database

# a process command line carries one of these = that role is running
ROLES: tuple[tuple[str, str], ...] = (
    ("gateway", "storyagent.gateway"),
    ("worker", "storyagent worker"),
    ("serve", "storyagent serve"),
)
SLACK_SEC = 5.0


@dataclass(frozen=True)
class Finding:
    level: str          # ok | warn | fail
    code: str
    detail: str = ""

    def line(self) -> str:
        return f"[{self.level}] {self.code}" + (f": {self.detail}" if self.detail else "")


def parse_etime(text: str) -> float | None:
    """``[[dd-]hh:]mm:ss`` (macOS ``ps -o etime``) → seconds; None when it is not that shape.

    macOS ``ps`` has no ``etimes`` keyword, only ``etime``, so the age arrives as this string.
    """
    text = text.strip()
    days = 0
    if "-" in text:
        head, text = text.split("-", 1)
        if not head.isdigit():
            return None
        days = int(head)
    parts = text.split(":")
    try:
        if len(parts) == 2:
            hours, minutes, seconds = 0, int(parts[0]), float(parts[1])
        elif len(parts) == 3:
            hours, minutes, seconds = int(parts[0]), int(parts[1]), float(parts[2])
        else:
            return None
    except ValueError:
        return None
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def parse_ps(text: str) -> list[tuple[int, float, str]]:
    """``ps -eo pid=,etime=,command=`` → ``[(pid, age_seconds, command)]`` (bad rows are skipped)."""
    out: list[tuple[int, float, str]] = []
    for raw in text.splitlines():
        parts = raw.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        age = parse_etime(parts[1])
        if age is None:
            try:
                age = float(parts[1])
            except ValueError:
                continue
        out.append((pid, age, parts[2]))
    return out


def roles_of(processes: Iterable[tuple[int, float, str]]) -> dict[str, list[tuple[int, float, str]]]:
    """Group the process list by the role its command line names."""
    found: dict[str, list[tuple[int, float, str]]] = {role: [] for role, _ in ROLES}
    for pid, age, command in processes:
        for role, needle in ROLES:
            if needle in command and pid not in {p[0] for p in found[role]}:
                found[role].append((pid, age, command))
    return found


def _age_text(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}min"
    return f"{seconds / 3600:.1f}h"


def freshness(processes: Sequence[tuple[int, float, str]], head_epoch: float, now: float,
              slack: float = SLACK_SEC) -> list[Finding]:
    """Every role must have a process that started *after* the checked-out commit was written."""
    found = roles_of(processes)
    out: list[Finding] = []
    for role, _ in ROLES:
        procs = found.get(role) or []
        if not procs:
            out.append(Finding("warn", f"missing:{role}", "no process with this command line is running"))
            continue
        pid, age, _ = min(procs, key=lambda p: p[1])
        started = now - age
        if started + slack < head_epoch:
            out.append(Finding("fail", f"stale:{role}",
                               f"pid {pid} started {_age_text(head_epoch - started)} before the commit on disk; "
                               "restart the service (scripts/start.sh)"))
        else:
            out.append(Finding("ok", f"fresh:{role}", f"pid {pid}, started {_age_text(age)} ago"))
    return out


def _model_blocks(path: Path) -> dict[str, dict[str, set[str]]]:
    data = tomllib.loads(path.read_text("utf-8"))
    out: dict[str, dict[str, set[str]]] = {}
    for ref, block in (data.get("models") or {}).items():
        if not isinstance(block, dict):
            continue
        raw = block.get("params")
        params: dict[str, Any] = raw if isinstance(raw, dict) else {}
        out[ref] = {"keys": set(block) - {"params"}, "params": set(params)}
    return out


def config_drift(config_dir: Path, examples_dir: Path) -> list[Finding]:
    """Keys the shipped example sets for a model but the operator's own block leaves out.

    Informational only: an operator may leave a key out on purpose (``rating`` is the common one). It is listed so a
    key that disappeared by accident shows up at the next upgrade instead of three weeks later in the asset table.
    """
    try:
        mine = _model_blocks(config_dir / "models.toml")
    except (OSError, tomllib.TOMLDecodeError):
        return []
    examples: dict[str, dict[str, set[str]]] = {}
    if examples_dir.is_dir():
        for path in sorted(examples_dir.glob("*/models.toml")):
            try:
                for ref, block in _model_blocks(path).items():
                    examples.setdefault(ref, block)
            except (OSError, tomllib.TOMLDecodeError):
                continue
    out: list[Finding] = []
    for ref in sorted(mine):
        example = examples.get(ref)
        if not example:
            continue
        for key in sorted(example["keys"] - mine[ref]["keys"]):
            out.append(Finding("warn", f"config:{ref}.{key}", "set in the shipped example, not in your config"))
        for key in sorted(example["params"] - mine[ref]["params"]):
            out.append(Finding("warn", f"config:{ref}.params.{key}",
                               "set in the shipped example, not in your config"))
    if not out:
        out.append(Finding("ok", "config:examples", "every model block carries the keys the example sets"))
    return out


def stale_leases(db: Database, now_iso: str) -> list[Finding]:
    """Jobs still marked running whose lease expired — a worker reclaims them when it starts."""
    try:
        rows = db.conn.execute(
            "SELECT id, model_ref, lease_expires_at FROM media_jobs "
            "WHERE status='running' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?", (now_iso,)).fetchall()
    except Exception:                                        # noqa: BLE001 - a missing table is not a finding here
        return []
    if not rows:
        return [Finding("ok", "leases", "no job sits on an expired lease")]
    return [Finding("warn", f"lease:{row['id'][:12]}",
                    f"{row['model_ref']} lease expired at {row['lease_expires_at']}; the worker requeues it at start")
            for row in rows]


def api_reachable(host: str, port: int, timeout: float = 5.0, opener: Any = None) -> Finding:
    """Any HTTP answer from ``/api/update`` counts (401 = the backend is up and wants a login)."""
    url = f"http://{host or '127.0.0.1'}:{port}/api/update"
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(url, timeout=timeout) as reply:
            status = getattr(reply, "status", 200)
    except urllib.error.HTTPError as exc:
        status = exc.code
    except Exception as exc:                                 # noqa: BLE001 - connection refused, timeout, ...
        return Finding("fail", "api", f"{url}: {type(exc).__name__}: {exc}")
    if 200 <= status < 500:
        return Finding("ok", "api", f"HTTP {status}")
    return Finding("fail", "api", f"HTTP {status} at {url}")


def verify(settings: Settings, root: Path, db: Database, *, processes: Sequence[tuple[int, float, str]],
           head_epoch: float, now: float, now_iso: str, api_finding: Finding | None = None) -> list[Finding]:
    """All checks in one list (the caller supplies the process snapshot, so this stays testable)."""
    findings: list[Finding] = []
    findings += freshness(processes, head_epoch, now)
    findings += config_drift(Path(settings.config_dir), root / "docs" / "examples")
    if api_finding is None:
        api = settings.api
        api_finding = api_reachable(str(api.get("host") or "127.0.0.1"), int(api.get("port") or 0))
    findings.append(api_finding)
    findings += stale_leases(db, now_iso)
    return findings
