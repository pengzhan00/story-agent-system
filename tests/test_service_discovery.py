from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from storyagent.config import ServiceConfig, load_settings
from storyagent.config.service_discovery import phosphene_url
from storyagent.media.adapters._http import ServiceClient


def announce(root: Path, port: int = 8931, **overrides: object) -> Path:
    root.mkdir(exist_ok=True)
    path = root / f"{port}.json"
    record = {"app": "phosphene", "distribution": "mac-app", "pid": os.getpid(),
              "port": port, "url": f"http://127.0.0.1:{port}", "started_at": "2026-12-23T12:00:00+0800"}
    path.write_text(json.dumps({**record, **overrides}))
    return path


def test_existing_http_client_and_health_follow_app_port_changes(tmp_path: Path) -> None:
    service = ServiceConfig("phosphene", "http://127.0.0.1:8930", "/status", discovery_dir=str(tmp_path))
    client = ServiceClient(service)
    assert client.url("/generate") == "http://127.0.0.1:8930/generate"
    old = announce(tmp_path)
    assert client.url("/generate") == "http://127.0.0.1:8931/generate"
    assert service.health_url == "http://127.0.0.1:8931/status"
    old.unlink()
    announce(tmp_path, port=8932)
    assert client.url("/generate") == "http://127.0.0.1:8932/generate"


@pytest.mark.parametrize("overrides", [
    {"url": "http://example.com:8931"}, {"pid": -1}, {"pid": True}, {"port": True},
    {"distribution": "pinokio"}, {"app": "other"}, {"port": 70000},
])
def test_invalid_or_other_announcements_are_ignored(tmp_path: Path, overrides: dict[str, object]) -> None:
    announce(tmp_path, **overrides)
    assert phosphene_url("http://localhost:8930", str(tmp_path)) == "http://localhost:8930"


def test_stale_process_and_malformed_files_fall_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    announce(tmp_path)
    (tmp_path / "bad.json").write_text("not json")

    def dead(*_args: object, **_kwargs: object) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(subprocess, "run", dead)
    assert phosphene_url("http://localhost:8930", str(tmp_path)) == "http://localhost:8930"


def test_remote_pinned_and_disabled_services_keep_configured_url(tmp_path: Path) -> None:
    announce(tmp_path)
    assert phosphene_url("https://video.example.com", str(tmp_path)) == "https://video.example.com"
    assert phosphene_url("http://localhost:8930", "") == "http://localhost:8930"
    disabled = ServiceConfig("phosphene", "http://localhost:8930", enabled=False, discovery_dir=str(tmp_path))
    assert disabled.endpoint == disabled.url
    settings = load_settings({"STORY_AGENT_HOME": str(tmp_path), "STORY_AGENT_PHOSPHENE_URL": "http://localhost:9000"})
    assert settings.service("phosphene").discovery_dir == ""
    assert settings.service("phosphene").endpoint == "http://localhost:9000"


def test_explicit_local_url_does_not_inherit_discovery(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "services.toml").write_text('[services.phosphene]\nurl = "http://127.0.0.1:12345"\n')
    settings = load_settings({"STORY_AGENT_HOME": str(tmp_path)})
    assert settings.service("phosphene").discovery_dir == ""
    assert settings.service("phosphene").health_url == "http://127.0.0.1:12345/status"
