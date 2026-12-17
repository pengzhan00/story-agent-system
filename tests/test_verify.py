"""`storyagent update verify`: process freshness, config drift against the shipped examples, the API, stale leases."""
from __future__ import annotations

import urllib.error
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from storyagent.verify import (
    Finding,
    api_reachable,
    config_drift,
    freshness,
    parse_etime,
    parse_ps,
    roles_of,
    stale_leases,
)


def test_parse_etime_reads_the_macos_ps_shape() -> None:
    assert parse_etime("30") is None and parse_etime("00:00") == 0
    assert parse_etime("04:05") == 245 and parse_etime("03:07:20") == 11240
    assert parse_etime("04-03:45:25") == 4 * 86400 + 3 * 3600 + 45 * 60 + 25
    assert parse_etime("junk") is None

NOW = 1_800_000_000.0
COMMIT = NOW - 600          # the checkout was written ten minutes ago


def test_parse_ps_reads_pid_age_and_command_and_skips_junk() -> None:
    text = ("  101   30 python -m storyagent worker\njunk line\n"
            "  202 4000 /usr/bin/python -m storyagent.gateway --port 8765\n")
    rows = parse_ps(text)
    assert rows == [(101, 30.0, "python -m storyagent worker"),
                    (202, 4000.0, "/usr/bin/python -m storyagent.gateway --port 8765")]


def test_roles_are_told_apart_by_command_line() -> None:
    rows = parse_ps("  1 10 python -m storyagent worker\n  2 10 python -m storyagent serve --port 1\n"
                    "  3 10 python -m storyagent.gateway --host 127.0.0.1\n  4 10 /bin/zsh\n")
    found = roles_of(rows)
    assert [p[0] for p in found["worker"]] == [1]
    assert [p[0] for p in found["serve"]] == [2]
    assert [p[0] for p in found["gateway"]] == [3]


def test_a_worker_started_before_the_commit_fails_the_check() -> None:
    """The failure that looked like "I restarted it": the worker predates the code on disk."""
    rows = parse_ps("  101 30000 python -m storyagent worker\n  102 30 python -m storyagent serve\n"
                    "  103 30 python -m storyagent.gateway\n")
    out = freshness(rows, COMMIT, NOW)
    by_code = {f.code: f for f in out}
    assert by_code["stale:worker"].level == "fail"
    assert "restart" in by_code["stale:worker"].detail
    assert by_code["fresh:serve"].level == "ok" and by_code["fresh:gateway"].level == "ok"


def test_a_restarted_worker_after_the_commit_is_fresh() -> None:
    rows = parse_ps("  101 30 python -m storyagent worker\n  102 30 python -m storyagent serve\n"
                    "  103 30 python -m storyagent.gateway\n")
    assert all(f.level == "ok" for f in freshness(rows, COMMIT, NOW))


def test_a_missing_role_is_a_warning_not_a_failure() -> None:
    rows = parse_ps("  101 30 python -m storyagent worker\n")
    out = {f.code: f for f in freshness(rows, COMMIT, NOW)}
    assert out["missing:serve"].level == "warn" and out["missing:gateway"].level == "warn"


def test_an_unknown_role_never_matches_the_role_needles() -> None:
    rows = parse_ps("  9 5 /Users/x/venv/bin/python -m storyagent worker --once\n")
    assert roles_of(rows)["worker"][0][0] == 9


def test_config_drift_names_a_key_the_example_sets_and_the_config_leaves_out(tmp_path: Path) -> None:
    config, examples = tmp_path / "config", tmp_path / "docs" / "examples"
    config.mkdir(parents=True)
    (examples / "drawthings-lustify").mkdir(parents=True)
    (examples / "drawthings-lustify" / "models.toml").write_text(
        '[models."lustify-krea2-drawthings"]\nkind = "image.generate"\nrating = "restricted"\n'
        '[models."lustify-krea2-drawthings".params]\nwidth = 704\n', encoding="utf-8")
    (config / "models.toml").write_text(
        '[models."lustify-krea2-drawthings"]\nkind = "image.generate"\n'
        '[models."lustify-krea2-drawthings".params]\nwidth = 704\n', encoding="utf-8")
    out = config_drift(config, examples)
    codes = [f.code for f in out]
    assert "config:lustify-krea2-drawthings.rating" in codes
    assert all(f.level == "warn" for f in out)


def test_config_drift_is_quiet_when_the_blocks_agree(tmp_path: Path) -> None:
    config, examples = tmp_path / "config", tmp_path / "docs" / "examples"
    config.mkdir(parents=True)
    examples.mkdir(parents=True)
    (examples / "x").mkdir()
    (examples / "x" / "models.toml").write_text('[models."m"]\nkind = "image.generate"\n', encoding="utf-8")
    (config / "models.toml").write_text('[models."m"]\nkind = "image.generate"\n', encoding="utf-8")
    out = config_drift(config, examples)
    assert [f.level for f in out] == ["ok"]


def test_a_missing_config_is_not_a_drift_finding(tmp_path: Path) -> None:
    assert config_drift(tmp_path / "nope", tmp_path / "docs") == []


class _Conn:
    def __init__(self, rows: list[dict[str, str]]) -> None:
        self.rows = rows

    def execute(self, *_args: object) -> _Conn:
        return self

    def fetchall(self) -> list[dict[str, str]]:
        return self.rows


def test_a_job_sitting_on_an_expired_lease_is_reported() -> None:
    db: Any = SimpleNamespace(conn=_Conn([
        {"id": "abcdef0123456789", "model_ref": "m", "lease_expires_at": "2026-12-12T11:35:40Z"}]))
    out = stale_leases(db, "2026-12-12T20:00:00Z")
    assert [f.level for f in out] == ["warn"] and out[0].code == "lease:abcdef012345"
    assert "requeue" in out[0].detail


def test_no_expired_lease_is_ok() -> None:
    db: Any = SimpleNamespace(conn=_Conn([]))
    assert [f.level for f in stale_leases(db, "2026-12-12T20:00:00Z")] == ["ok"]


class _Reply:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> _Reply:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def test_the_api_counts_as_alive_when_it_wants_a_login() -> None:
    assert api_reachable("127.0.0.1", 8765, opener=lambda _u, timeout: _Reply(401)).level == "ok"


def test_the_api_fails_when_nothing_listens() -> None:
    def refuse(_url: str, timeout: float) -> object:
        raise urllib.error.URLError("connection refused")

    out = api_reachable("127.0.0.1", 1, opener=refuse)
    assert out.level == "fail" and "URLError" in out.detail


def test_an_http_error_from_the_api_still_means_the_process_is_up() -> None:
    def unauthorized(_url: str, timeout: float) -> object:
        raise urllib.error.HTTPError(_url, 401, "unauthorized", None, None)

    assert api_reachable("127.0.0.1", 8765, opener=unauthorized).level == "ok"


def test_finding_line_carries_level_code_and_detail() -> None:
    assert Finding("fail", "stale:worker", "why").line() == "[fail] stale:worker: why"
    assert Finding("ok", "api").line() == "[ok] api"
