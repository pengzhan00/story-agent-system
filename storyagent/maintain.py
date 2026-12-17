"""Maintenance tasks an operator can trigger from the web: prune orphaned shot specs/assets and old history logs."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from storyagent.db import Database
from storyagent.util import iso_at

from .media.specs import SpecStore

# (table, time column): the history tables, newest-first by age.
HISTORY_TABLES: tuple[tuple[str, str], ...] = (
    ("audit_log", "at"),
    ("generation_logs", "created_at"),
    ("job_events", "ts"),
)


def prune_orphans(specs: SpecStore, project_id: int, *, dry_run: bool = False) -> dict[str, int]:
    """Drop shot.keyframe/shot.video specs whose shot no longer exists, and their assets."""
    return specs.prune_orphan_shots(project_id, dry_run=dry_run)


def prune_history(
    db: Database, *, days: int = 30, project_id: int | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """Delete rows older than ``days`` days from the history tables (audit log, LLM logs, job events). With
    ``project_id`` only that project's rows go (job events through the jobs they belong to)."""
    if days < 1:
        raise ValueError("days must be at least 1")
    cutoff = iso_at(time.time() - days * 86400)
    deleted: dict[str, int] = {}
    for table, col in HISTORY_TABLES:
        where: str = f"{col} < ?"
        args: list[Any] = [cutoff]
        if project_id is not None:
            where += (" AND job_id IN (SELECT id FROM media_jobs WHERE project_id=?)" if table == "job_events"
                      else " AND project_id=?")
            args.append(project_id)
        if dry_run:
            n = db.conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", args).fetchone()[0]
        else:
            n = db.conn.execute(f"DELETE FROM {table} WHERE {where}", args).rowcount
        deleted[table] = n
    if not dry_run:
        db.conn.commit()
    return {"days": days, "total": sum(deleted.values()), "deleted": deleted}


def prune_backups(home: Path, *, keep: int = 3, dry_run: bool = False) -> dict[str, Any]:
    """Remove old pre-upgrade DB snapshots and update logs under ``home``, keeping the newest ``keep``."""
    if keep < 1:
        raise ValueError("keep must be at least 1")
    db_baks = sorted(home.glob("storyagent.db.bak-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    # Keep matching -wal/-shm sidecars only if their base snapshot is kept.
    kept_bases = {p.name.removesuffix("-wal").removesuffix("-shm") for p in db_baks[:keep]}
    old_baks = [p for p in db_baks[keep:] if p.name.removesuffix("-wal").removesuffix("-shm") not in kept_bases]
    logs_dir = home / "logs"
    update_logs = (sorted(logs_dir.glob("update-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
                   if logs_dir.is_dir() else [])
    old_logs = update_logs[keep * 3:]
    removed: list[str] = []
    freed = 0
    for path in [*old_baks, *old_logs]:
        if not path.is_file():
            continue
        freed += path.stat().st_size
        removed.append(str(path.relative_to(home)))
        if not dry_run:
            path.unlink(missing_ok=True)
    return {"keep": keep, "removed": removed, "count": len(removed), "freed_bytes": freed}
