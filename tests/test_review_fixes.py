"""Regression tests for all P0/P1/P2 independent review findings (4ec4a01)."""
from __future__ import annotations

import base64
import io
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from storyagent.api.app import create_app
from storyagent.auth import AuthStore, User, decide
from storyagent.compose.qc import check_clip_quality
from storyagent.config import Settings
from storyagent.db import Database, migrate
from storyagent.launcher import Launcher, LaunchError
from storyagent.llm.router import LLMRouter, active_llm_services
from storyagent.media.contracts import AdapterError, MediaJob, MediaKind
from storyagent.media.inpaint import resolve_inpaint_paths, save_mask_data_url
from storyagent.media.ledger import Ledger, NewAsset
from storyagent.projects import ProjectStore


def _png_data_url(width: int = 8, height: int = 8, *, white: bool = False) -> str:
    try:
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (width, height), (255, 255, 255) if white else (0, 0, 0)).save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except ImportError:
        raw = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
            b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _db(settings: Settings) -> Database:
    db = Database(settings.db_path)
    migrate(db)
    return db


def _complete(ledger: Ledger, job_id: str, asset: NewAsset):
    ledger.claim(job_id, "test-worker", 60.0)
    return ledger.complete(job_id, "test-worker", [asset])[0]


def test_purge_keeps_shared_file_and_unlinks_publication_asset(fsettings: Settings) -> None:
    db = _db(fsettings)
    store = ProjectStore(db, fsettings)
    ledger = Ledger(db, fsettings)
    p1 = store.create("ProjA", description="first project")
    p2 = store.create("ProjB", description="second project")

    shared_rel = "projects/shared/img.png"
    shared_abs = fsettings.home / shared_rel
    shared_abs.parent.mkdir(parents=True, exist_ok=True)
    shared_abs.write_bytes(b"png-bytes")

    outside = fsettings.home.parent / "outside_escape.txt"
    outside.write_bytes(b"keep-me")

    j1, _ = ledger.enqueue(MediaJob(kind=MediaKind.IMAGE_GENERATE, model_ref="fake-image", project_id=p1.id, inputs={}))
    j2, _ = ledger.enqueue(MediaJob(kind=MediaKind.IMAGE_GENERATE, model_ref="fake-image", project_id=p2.id, inputs={}))
    a1 = _complete(ledger, j1.id, NewAsset(kind="image.generate", slot="hero", path=shared_rel, sha256="a1", bytes=9))
    _complete(ledger, j2.id, NewAsset(kind="image.generate", slot="hero", path=shared_rel, sha256="a2", bytes=9))

    # Also test path outside settings.home is never deleted
    j3, _ = ledger.enqueue(MediaJob(kind=MediaKind.IMAGE_GENERATE, model_ref="fake-image", project_id=p1.id, inputs={}))
    _complete(
        ledger,
        j3.id,
        NewAsset(kind="image.generate", slot="escape", path="../outside_escape.txt", sha256="a3", bytes=7),
    )

    # Add a publication referencing a1 (must not fail with 409 or lose a1)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO publication_targets(id, platform, account, name)"
            " VALUES ('t1', 'local', 'acct', 'Local')"
        )
        conn.execute(
            "INSERT INTO publications(id, target_id, project_id, status, revision, actor, created_at, updated_at)"
            " VALUES ('pub1', 't1', ?, 'draft', 1, 'op', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            (p1.id,),
        )
        conn.execute(
            "INSERT INTO publication_revisions(publication_id, revision, title, body, items, actor, created_at)"
            " VALUES ('pub1', 1, 't', 'b', '[]', 'op', '2026-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO publication_items(publication_id, revision, position, asset_id, role, sha256)"
            " VALUES ('pub1', 1, 0, ?, 'cover', 'a1')",
            (a1.id,),
        )

    store.trash(p1.id)
    store.purge(p1.id)

    assert shared_abs.is_file(), "shared file still referenced by ProjB and publication must remain"
    assert outside.is_file(), "path outside data home must never be deleted"
    pub_asset = ledger.get_asset(a1.id)
    assert pub_asset.project_id is None


def test_recycle_bin_permissions_consistent(fsettings: Settings) -> None:
    writer = replace(fsettings.auth.roles["editor"], name="writer", write=True, create_project=False, admin=False)
    cfg = replace(fsettings.auth, mode="token", roles={**fsettings.auth.roles, "writer": writer})
    user = User(id=1, username="w", display_name="W", role="writer", active=True, last_login_at=None, created_at="")
    for method, path in (
        ("DELETE", "/api/projects/1"),
        ("POST", "/api/projects/1/restore"),
        ("POST", "/api/projects/1/purge"),
        ("POST", "/api/projects/restore-trash"),
        ("POST", "/api/projects/purge-trash"),
    ):
        assert decide(cfg, user, method, path) == "forbidden", (
            f"writer without create_project should not be allowed {method} {path}"
        )


def test_batch_redo_and_inpaint_auth_and_prevalidation(fsettings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    auth_cfg = replace(fsettings.auth, mode="token")
    s = replace(fsettings, auth=auth_cfg)
    db = _db(s)
    auth = AuthStore(db, s)
    auth.create_user("op", "pass12345", "producer")
    store = ProjectStore(db, s)
    ledger = Ledger(db, s)
    p = store.create("AdultProj", description="story", rating="restricted")

    img_rel = "projects/adult/hero.png"
    img_abs = s.home / img_rel
    img_abs.parent.mkdir(parents=True, exist_ok=True)
    img_abs.write_bytes(b"png")
    j, _ = ledger.enqueue(MediaJob(kind=MediaKind.IMAGE_GENERATE, model_ref="fake-image", project_id=p.id, inputs={}))
    asset = _complete(
        ledger,
        j.id,
        NewAsset(kind="image.generate", slot="hero", path=img_rel, sha256="x", bytes=3, rating="restricted"),
    )

    called = {"llm": 0}
    monkeypatch.setattr(
        "storyagent.api.routes_assets.AgentRunner.run",
        lambda *a, **kw: called.__setitem__("llm", called["llm"] + 1),
    )

    with TestClient(create_app(s), raise_server_exceptions=False) as client:
        assert client.post("/api/auth/login", json={"username": "op", "password": "pass12345"}).status_code == 200
        # Locked adult content must be rejected with zero LLM calls and zero mask files written
        r1 = client.post("/api/assets/batch-redo", json={"asset_ids": [asset.id], "instruction": "brighter"})
        assert r1.status_code == 403
        r2 = client.post(
            f"/api/assets/{asset.id}/inpaint",
            json={"mask_data_url": _png_data_url(), "instruction": "fix"},
        )
        assert r2.status_code == 403
        assert called["llm"] == 0
        assert not (s.home / "work" / "masks").exists()

        # Pre-validation: missing second asset must return 404 before any LLM call or enqueue
        p_sfw = store.create("SfwProj", description="story")
        j_sfw, _ = ledger.enqueue(
            MediaJob(kind=MediaKind.IMAGE_GENERATE, model_ref="fake-image", project_id=p_sfw.id, inputs={}),
        )
        a_sfw = _complete(
            ledger, j_sfw.id, NewAsset(kind="image.generate", slot="hero", path=img_rel, sha256="y", bytes=3),
        )
        r3 = client.post(
            "/api/assets/batch-redo",
            json={"asset_ids": [a_sfw.id, "missing-id"], "instruction": "brighter"},
        )
        assert r3.status_code == 404
        assert called["llm"] == 0


def test_resolve_inpaint_paths_rejects_escape_and_cross_project(fsettings: Settings) -> None:
    db = _db(fsettings)
    store = ProjectStore(db, fsettings)
    ledger = Ledger(db, fsettings)
    p1 = store.create("P1", description="story")
    p2 = store.create("P2", description="story")
    rel = "projects/p1/a.png"
    (fsettings.home / rel).parent.mkdir(parents=True, exist_ok=True)
    (fsettings.home / rel).write_bytes(b"img")
    j, _ = ledger.enqueue(MediaJob(kind=MediaKind.IMAGE_GENERATE, model_ref="fake-image", project_id=p1.id, inputs={}))
    a1 = _complete(ledger, j.id, NewAsset(kind="image.generate", slot="s", path=rel, sha256="h", bytes=3))
    mask_rel = save_mask_data_url(fsettings.home, a1.id, _png_data_url())

    with pytest.raises(AdapterError):
        resolve_inpaint_paths(fsettings, ledger, project_id=p2.id, source_asset_id=a1.id, mask_rel=mask_rel)
    with pytest.raises(AdapterError):
        resolve_inpaint_paths(fsettings, ledger, project_id=p1.id, source_asset_id=a1.id, mask_rel="../escape.png")
    base, mask = resolve_inpaint_paths(fsettings, ledger, project_id=p1.id, source_asset_id=a1.id, mask_rel=mask_rel)
    assert base.is_file() and mask.is_file()


def test_llm_service_lease_and_managed_only_stop(fsettings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    router = LLMRouter(fsettings, _db(fsettings))
    assert active_llm_services(fsettings.home) == set()
    with router._service_lease("omlx"):
        assert "omlx" in active_llm_services(fsettings.home)
    assert active_llm_services(fsettings.home) == set()

    s = replace(
        fsettings,
        services={**fsettings.services, "omlx": replace(fsettings.services["omlx"], enabled=True)},
        launch={**fsettings.launch, "omlx": {
            "argv": ["echo"], "cwd": "", "bulk": False, "launcher": False,
            "timeout_sec": 5, "hint_key": "", "stop": "port", "auto_start": True, "env": {},
        }},
    )
    launcher = Launcher(s)
    monkeypatch.setattr(launcher, "listeners", lambda name: [(99999, "external-omlx")])
    with pytest.raises(LaunchError) as exc_info:
        launcher.stop("omlx", managed_only=True)
    assert exc_info.value.code == "launch_foreign"


def test_check_clip_quality_catches_unclosed_freeze_to_end(
    fsettings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    clip = tmp_path / "frozen.mp4"
    clip.write_bytes(b"mp4")
    monkeypatch.setattr("storyagent.compose.qc.find_tool", lambda s, t: Path("/usr/bin/ffmpeg"))
    monkeypatch.setattr(
        "storyagent.compose.qc._stderr",
        lambda *a, **kw: "[freezedetect @ 0x1] lavfi.freezedetect.freeze_start: 0\n",
    )
    reason = check_clip_quality(fsettings, "video.generate", clip, 4.0)
    assert reason is not None and "frozen video" in reason


def test_purge_rollback_preserves_files_and_outbox_rechecks_refs(fsettings: Settings) -> None:
    db = _db(fsettings)
    store = ProjectStore(db, fsettings)
    ledger = Ledger(db, fsettings)
    p = store.create("RollbackProj", description="story")
    rel = "projects/rollback/img.png"
    abs_path = fsettings.home / rel
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_bytes(b"keep-on-rollback")

    j, _ = ledger.enqueue(MediaJob(kind=MediaKind.IMAGE_GENERATE, model_ref="fake-image", project_id=p.id, inputs={}))
    _complete(ledger, j.id, NewAsset(kind="image.generate", slot="hero", path=rel, sha256="rb1", bytes=16))
    store.trash(p.id)

    # Simulate a DB failure right before commit via a temporary SQLite trigger on pending_file_deletes
    db.conn.execute(
        "CREATE TRIGGER fail_pending_insert BEFORE INSERT ON pending_file_deletes"
        " BEGIN SELECT RAISE(ABORT, 'simulated commit failure'); END;"
    )
    with pytest.raises(Exception, match="simulated commit failure"):
        store.purge(p.id)
    assert abs_path.is_file(), "file must not be deleted when DB transaction rolls back"
    assert store.get(p.id).status == "trashed"
    db.conn.execute("DROP TRIGGER fail_pending_insert")

    # Outbox retry: if a pending delete is queued while a live asset still references it, flush skips unlink
    p2 = store.create("RefProj", description="story")
    j2, _ = ledger.enqueue(MediaJob(kind=MediaKind.IMAGE_GENERATE, model_ref="fake-image", project_id=p2.id, inputs={}))
    _complete(ledger, j2.id, NewAsset(kind="image.generate", slot="hero", path=rel, sha256="rb2", bytes=16))
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO pending_file_deletes(path, created_at) VALUES (?, '2026-01-01T00:00:00Z')",
            (rel,),
        )
    assert store.flush_pending_deletes() == 0
    assert abs_path.is_file()

    # Worker.tick() and build_context() automatically drain unreferenced outbox items
    orphan_rel = "projects/rollback/orphan.png"
    orphan_abs = fsettings.home / orphan_rel
    orphan_abs.write_bytes(b"orphan")
    with db.transaction() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO pending_file_deletes(path, created_at) VALUES (?, '2026-01-01T00:00:00Z')",
            (orphan_rel,),
        )
    from storyagent.api.app import build_context

    build_context(fsettings, db=db)
    assert not orphan_abs.exists()
    assert db.conn.execute("SELECT COUNT(*) FROM pending_file_deletes").fetchone()[0] == 0


def test_comfy_two_ref_workflow_accepts_single_ref_image(fsettings: Settings, tmp_path: Path) -> None:
    from dataclasses import replace as dc_replace

    from storyagent.media.adapters._http import ServiceClient
    from storyagent.media.adapters.comfy import ComfyAdapter
    from storyagent.media.contracts import JobContext

    wf_dir = tmp_path / "wf"
    wf_dir.mkdir(parents=True)
    wf_path = wf_dir / "krea2-edit.json"
    wf_path.write_text(
        '{"bindings":{"prompt":["4","text"],"ref_image":["20","image"],"ref_image_2":["21","image"]},'
        '"graph":{"4":{"class_type":"CLIPTextEncode","inputs":{"text":""}},'
        '"20":{"class_type":"LoadImage","inputs":{"image":"a.png"}},'
        '"21":{"class_type":"LoadImage","inputs":{"image":"b.png"}}}}'
    )
    ref = fsettings.home / "ref1.png"
    ref.write_bytes(b"png")
    ledger = Ledger(_db(fsettings), fsettings)
    base_job, _ = ledger.enqueue(
        MediaJob(
            kind=MediaKind.IMAGE_GENERATE, model_ref="fake-image",
            inputs={"prompt": "edit", "refs": ["ref1.png"]},
        ),
    )
    job = dc_replace(base_job, kind=MediaKind.IMAGE_EDIT, model_ref="krea2-edit", provider="comfy", params={})
    adapter = ComfyAdapter(ServiceClient(fsettings.service("comfy")), {"krea2-edit": "krea2-edit"}, user_dir=wf_dir)
    ctx = JobContext(job=job, settings=fsettings, work_dir=tmp_path / "work", log=lambda *a, **kw: None)
    assert adapter.validate(job, ctx) == []
    graph = adapter._graph(job, adapter.template(job), uploaded=["uploaded_0.png"])
    assert graph["20"]["inputs"]["image"] == "uploaded_0.png"
    assert graph["21"]["inputs"]["image"] == "uploaded_0.png"
