from __future__ import annotations

import hashlib
import mimetypes
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from storyagent.agents.runner import AgentRunner
from storyagent.content import mask_thumbnail, rate_asset
from storyagent.domain.enums import MediaKind, QualityTier
from storyagent.llm.errors import LLMError
from storyagent.llm.router import LLMRouter
from storyagent.media.inpaint import save_mask_data_url
from storyagent.media.ledger import NewAsset
from storyagent.util import home_file, new_id

from .context import ctx_of
from .errors import ApiError
from .schemas import AssetOut, AssetRating, StaleAsset, TextEdit
from .visibility import require_viewable

router = APIRouter(prefix="/api", tags=["assets"])


@router.get("/assets", response_model=list[AssetOut])
def list_assets(
    request: Request,
    project_id: int | None = None,
    shot_id: int | None = None,
    kind: str | None = None,
    slot: str | None = None,
    spec_id: str | None = None,
    current_only: bool = False,
    include_trashed: bool = False,
    kinds: Annotated[str | None, Query(description="comma-separated kinds, e.g. text.story,text.script")] = None,
    standalone: Annotated[bool, Query(description="only assets that belong to no project (workshop results)")] = False,
    newest_first: bool = False,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> list[AssetOut]:
    rows = ctx_of(request).ledger.list_assets(
        project_id=project_id, shot_id=shot_id, kind=kind, slot=slot, spec_id=spec_id,
        current_only=current_only, include_trashed=include_trashed, limit=limit, offset=offset,
        kinds=[k for k in (kinds or "").split(",") if k], standalone=standalone, newest_first=newest_first,
    )
    return [AssetOut.model_validate(a) for a in rows]


@router.get("/assets/{asset_id}", response_model=AssetOut)
def get_asset(asset_id: str, request: Request) -> AssetOut:
    return AssetOut.model_validate(ctx_of(request).ledger.get_asset(asset_id))


@router.get("/assets/{asset_id}/file", response_class=FileResponse)
def asset_file(asset_id: str, request: Request) -> FileResponse:
    """Stream the stored file (range requests supported, so <video>/<audio> can seek)."""
    ctx = ctx_of(request)
    asset = ctx.ledger.get_asset(asset_id)
    require_viewable(request, asset.rating, asset.project_id, what=asset.id)
    path = home_file(ctx.settings.home, asset.path)
    if path is None:  # a ledger path must never escape the data home
        raise ApiError(404, "not_found", "asset path outside the data home")
    if not path.is_file():
        raise ApiError(404, "asset_file_missing", asset.path)
    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=path.name, content_disposition_type="inline")


@router.get("/assets/{asset_id}/mask", response_class=FileResponse)
def asset_mask(asset_id: str, request: Request) -> FileResponse:
    """A tiny blurred picture of a restricted image or video, shown instead of the file while it is locked."""
    ctx = ctx_of(request)
    asset = ctx.ledger.get_asset(asset_id)
    if not ctx.settings.content.policy(asset.rating).mask_ui:
        raise ApiError(404, "not_found", asset_id)
    path = home_file(ctx.settings.home, asset.path)
    if path is None:
        raise ApiError(404, "not_found", "asset path outside the data home")
    cache = ctx.settings.home / "cache" / "mask" / f"{asset.id}.jpg"
    if not mask_thumbnail(ctx.settings, path, cache):
        raise ApiError(404, "not_found", asset_id)
    return FileResponse(cache, media_type="image/jpeg", content_disposition_type="inline")


@router.put("/assets/{asset_id}/text", response_model=AssetOut)
def edit_text_asset(asset_id: str, body: TextEdit, request: Request) -> AssetOut:
    """Save an edited story / script / transcript as a NEW version of the same slot (the one before stays as a
    candidate, so the edit can be undone by adopting it again)."""
    ctx = ctx_of(request)
    old = ctx.ledger.get_asset(asset_id)
    if not (old.kind.startswith("text.") or old.kind == "upload.text"):
        raise ApiError(422, "not_text_asset", old.kind)
    require_viewable(request, old.rating, old.project_id, what=old.id)
    src = home_file(ctx.settings.home, old.path)
    if src is None:
        raise ApiError(404, "not_found", "asset path outside the data home")
    dest = src.with_name(f"{new_id()}{src.suffix or '.md'}")
    data = body.text.encode("utf-8")
    dest.write_bytes(data)
    user = request.scope.get("state", {}).get("user")
    new = ctx.ledger.register_asset(
        NewAsset(
            kind=old.kind, slot=old.slot, path=str(dest.relative_to(ctx.settings.home)),
            sha256=hashlib.sha256(data).hexdigest(), bytes=len(data), metadata={**old.metadata, "edited_from": old.id},
            provenance={**old.provenance, "edited_by": str(user.username) if user else "local", "edited_from": old.id},
            rating=old.rating),
        project_id=old.project_id, shot_id=old.shot_id)
    return AssetOut.model_validate(new)


@router.put("/assets/{asset_id}/rating", response_model=AssetOut)
def rate_one_asset(asset_id: str, body: AssetRating, request: Request) -> AssetOut:
    """Set the rating of one asset by hand (nothing is rated by its model or plan). The file moves between the
    vault and the open folders when the ratings keep files in different places. Moving an asset to a *more* restricted
    rating only takes it out of sight, so a locked session may do that; revealing it again (a lower rating) needs the
    unlock and the age of both ratings. Written to the audit trail."""
    ctx = ctx_of(request)
    old = ctx.ledger.get_asset(asset_id)
    require_viewable(request, old.rating, old.project_id, what=old.id)
    content = ctx.settings.content
    hiding = (content.known(body.rating) and body.rating != old.rating
              and content.higher(old.rating, body.rating) == body.rating)
    if not hiding:
        require_viewable(request, body.rating, old.project_id, what=old.id)
    new = rate_asset(ctx.settings, ctx.ledger, asset_id, body.rating)
    if new.rating != old.rating:
        user = request.scope.get("state", {}).get("user")
        ctx.auth.audit("content.rate", user=user, actor="local", path=request.url.path, project_id=old.project_id,
                       detail={"asset": old.id, "from": old.rating, "to": new.rating})
    return AssetOut.model_validate(new)


@router.post("/assets/{asset_id}/adopt", response_model=AssetOut)
def adopt_asset(asset_id: str, request: Request) -> AssetOut:
    """Make this candidate the current asset of its slot (and resolve the review notes that asked for this redo)."""
    ctx = ctx_of(request)
    user = request.scope.get("state", {}).get("user")
    who = str(user.username) if user else "local"
    asset = ctx.ledger.adopt(asset_id, select=True, actor=who)
    ctx.review.adopted(asset, who)
    return AssetOut.model_validate(asset)


@router.post("/assets/{asset_id}/trash", response_model=AssetOut)
def trash_asset(asset_id: str, request: Request) -> AssetOut:
    """Soft delete: the file stays on disk, the record leaves its slot."""
    ledger = ctx_of(request).ledger
    ledger.get_asset(asset_id)
    return AssetOut.model_validate(ledger.trash_asset(asset_id))


@router.post("/assets/{asset_id}/restore", response_model=AssetOut)
def restore_asset(asset_id: str, request: Request) -> AssetOut:
    """Bring a trashed asset back (current again if its slot is free)."""
    ledger = ctx_of(request).ledger
    ledger.get_asset(asset_id)
    return AssetOut.model_validate(ledger.restore_asset(asset_id))


@router.post("/assets/{asset_id}/purge", response_model=AssetOut)
def purge_asset(asset_id: str, request: Request) -> AssetOut:
    """Hard delete: remove the row and its file from disk. Refused while the asset is current."""
    ledger = ctx_of(request).ledger
    ledger.get_asset(asset_id)
    return AssetOut.model_validate(ledger.purge_asset(asset_id))


@router.post("/assets/purge-project")
def purge_project_assets(request: Request, project_id: int, include_current: bool = False) -> dict[str, int]:
    """Hard-delete a project's assets. Trashed ones by default; ``include_current`` also takes the current assets
    (they are soft-deleted first, then hard-deleted). Published library assets are left alone."""
    ctx = ctx_of(request)
    ctx.projects.get(project_id)
    where = "project_id=?" if include_current else "project_id=? AND trashed_at IS NOT NULL"
    rows = ctx.ledger.db.conn.execute(
        f"SELECT id, is_current FROM media_assets WHERE {where}", (project_id,)).fetchall()
    purged = skipped = 0
    for r in rows:
        try:
            if r["is_current"]:
                ctx.ledger.trash_asset(r["id"])
            ctx.ledger.purge_asset(r["id"])
            purged += 1
        except Exception:  # noqa: BLE001 - published/current guards: count and keep going
            skipped += 1
    return {"purged": purged, "skipped": skipped}


@router.post("/assets/purge-trash")
def purge_trash_assets(request: Request) -> dict[str, int]:
    """Hard-delete every trashed asset (the recycle bin). Published library assets are left alone."""
    ctx = ctx_of(request)
    rows = ctx.ledger.db.conn.execute(
        "SELECT id, is_current FROM media_assets WHERE trashed_at IS NOT NULL").fetchall()
    purged = skipped = 0
    for r in rows:
        try:
            ctx.ledger.purge_asset(r["id"])
            purged += 1
        except Exception:  # noqa: BLE001 - published guard: count and keep going
            skipped += 1
    return {"purged": purged, "skipped": skipped}


@router.post("/assets/{asset_id}/purge-version")
def purge_asset_version(asset_id: str, request: Request) -> dict[str, int]:
    """Hard-delete every asset of the same spec version as this asset. Refused while any is current."""
    ledger = ctx_of(request).ledger
    a = ledger.get_asset(asset_id)
    if a.spec_id is None or a.spec_version is None:
        return {"purged": 0}
    return {"purged": ledger.purge_version(a.spec_id, a.spec_version)}


class BatchRedoBody(BaseModel):
    asset_ids: list[str] = Field(min_length=1)
    instruction: str = Field(min_length=1)
    n_candidates: int = Field(default=1, ge=1, le=4)
    tier: QualityTier = QualityTier.FINAL


@router.post("/assets/batch-redo")
def batch_redo_assets(body: BatchRedoBody, request: Request) -> dict[str, Any]:
    """Rewrite prompts with AI for multiple selected assets and queue redo jobs."""
    ctx = ctx_of(request)
    # Phase 1: validate every asset, its viewable/rating authorization, spec, and project before any LLM call or write.
    targets: list[tuple[Any, Any, Any]] = []
    results: list[dict[str, Any]] = []
    seen_specs: set[str] = set()
    skipped = 0
    for asset_id in body.asset_ids:
        a = ctx.ledger.get_asset(asset_id)
        require_viewable(request, a.rating, a.project_id, what=a.id)
        if a.project_id is None or not a.spec_id or a.spec_id in seen_specs:
            skipped += 1
            results.append({"asset_id": a.id, "status": "skipped"})
            continue
        seen_specs.add(a.spec_id)
        spec = ctx.specs.get(a.spec_id)
        project = ctx.projects.get(a.project_id)
        targets.append((a, spec, project))

    # Phase 2: execute per-item AI rewrite + spec edit + regenerate outside any outer write transaction.
    router_ = LLMRouter(ctx.settings, ctx.db)
    runner = AgentRunner(ctx.settings, router_)
    job_ids: list[str] = []
    updated = 0
    last_llm_err: LLMError | None = None
    for a, spec, project in targets:
        purpose = (
            "image" if spec.kind.value.startswith("image")
            else "video" if spec.kind.value.startswith("video")
            else "text"
        )
        try:
            res = runner.run(
                "prompt.suggest",
                {"purpose": purpose, "text": spec.prompt, "style": "plain",
                 "instruction": body.instruction.strip(), "language": "English"},
                project_id=a.project_id,
            )
        except LLMError as exc:
            last_llm_err = exc
            results.append({"asset_id": a.id, "status": "error", "error": f"llm_{exc.code}", "detail": exc.message})
            continue
        rewritten = str(res.data.get("text", "")).strip()
        if rewritten and rewritten != spec.prompt:
            ctx.specs.edit(
                a.project_id, spec.subject_type, spec.subject_id, spec.slot,
                prompt=rewritten, author="user", note=f"batch rework: {body.instruction.strip()[:100]}",
            )
        updated += 1
        jobs = ctx.specs.regenerate(
            a.project_id, spec.subject_type, spec.subject_id, spec.slot,
            n_candidates=body.n_candidates, vary_seed=True, tier=body.tier,
            shot_id=a.shot_id, project_settings=project.settings,
        )
        item_job_ids = [j.id for j in jobs]
        job_ids.extend(item_job_ids)
        results.append({"asset_id": a.id, "status": "queued", "job_ids": item_job_ids})
    if targets and updated == 0 and last_llm_err is not None:
        raise ApiError(502, f"llm_{last_llm_err.code}", last_llm_err.message) from last_llm_err
    return {"queued": len(job_ids), "updated": updated, "skipped": skipped, "job_ids": job_ids, "results": results}


class InpaintBody(BaseModel):
    mask_data_url: str = Field(min_length=20)
    instruction: str = Field(min_length=1)
    prompt: str = ""
    feather_px: int = Field(default=12, ge=0, le=64)
    n_candidates: int = Field(default=1, ge=1, le=4)
    tier: QualityTier = QualityTier.FINAL


@router.post("/assets/{asset_id}/inpaint")
def inpaint_asset(asset_id: str, body: InpaintBody, request: Request) -> dict[str, Any]:
    """Queue a mask-composited local inpaint job for an image asset using an image.edit model."""
    ctx = ctx_of(request)
    a = ctx.ledger.get_asset(asset_id)
    require_viewable(request, a.rating, a.project_id, what=a.id)
    if not a.kind.startswith("image."):
        raise ApiError(422, "invalid", "only image assets support local inpainting")
    src_path = home_file(ctx.settings.home, a.path)
    if src_path is None or not src_path.is_file():
        raise ApiError(404, "asset_file_missing", a.path)
    edit_prompt = body.prompt.strip()
    if not edit_prompt:
        base_prompt = ""
        if a.spec_id:
            try:
                base_prompt = ctx.specs.get(a.spec_id).prompt
            except Exception:  # noqa: BLE001
                base_prompt = ""
        prompt_text = base_prompt or body.instruction.strip()
        try:
            res = AgentRunner(ctx.settings, LLMRouter(ctx.settings, ctx.db)).run(
                "prompt.suggest",
                {
                    "purpose": "image",
                    "text": prompt_text,
                    "style": "plain",
                    "instruction": (
                        f"Edit only the masked region of <Picture 1>: {body.instruction.strip()}. "
                        "Keep everything else in <Picture 1> unchanged."
                    ),
                    "language": "English",
                },
                project_id=a.project_id,
            )
            edit_prompt = str(res.data.get("text", "")).strip()
        except LLMError as exc:
            raise ApiError(502, f"llm_{exc.code}", exc.message) from exc
    if "<Picture 1>" not in edit_prompt:
        edit_prompt = f"Edit <Picture 1>: {edit_prompt}"
    try:
        mask_rel = save_mask_data_url(ctx.settings.home, a.id, body.mask_data_url)
    except ValueError as exc:
        raise ApiError(422, "invalid", str(exc)) from exc
    cfg = ctx.settings
    proj_settings: dict[str, Any] | None = None
    if a.project_id is not None:
        from storyagent.api.routes_workflow import project_settings_for

        cfg = project_settings_for(ctx.settings, ctx.db, a.project_id)
        proj_settings = ctx.projects.get(a.project_id).settings
    model_ref = str(cfg.workflow.get("sfw_edit_model") or "") or cfg.default_model(MediaKind.IMAGE_EDIT.value).ref
    model = cfg.model(model_ref)
    from storyagent.media.contracts import MediaJob

    job_ids: list[str] = []
    for idx in range(body.n_candidates):
        job, _ = ctx.ledger.enqueue(
            MediaJob(
                kind=MediaKind.IMAGE_EDIT,
                model_ref=model.ref,
                project_id=a.project_id,
                shot_id=a.shot_id,
                spec_id=a.spec_id,
                spec_version=a.spec_version,
                slot=a.slot,
                tier=body.tier,
                seed=None if body.n_candidates == 1 else (idx + 1) * 10007,
                inputs={
                    "refs": [f"asset:{a.id}"],
                    "prompt": edit_prompt,
                    "mask_path": mask_rel,
                    "source_asset_id": a.id,
                    "feather_px": body.feather_px,
                },
            ),
            project_settings=proj_settings,
        )
        job_ids.append(job.id)
    return {"queued": len(job_ids), "job_ids": job_ids, "prompt": edit_prompt, "mask_path": mask_rel}


@router.get("/projects/{project_id}/stale", response_model=list[StaleAsset], tags=["specs"])
def stale_assets(project_id: int, request: Request) -> list[StaleAsset]:
    """Current assets that were generated from an older spec version than the latest."""
    ctx = ctx_of(request)
    ctx.projects.get(project_id)
    return [
        StaleAsset(asset=AssetOut.model_validate(a), latest_spec_version=v)
        for a, v in ctx.specs.stale_assets(project_id)
    ]
