"""The two stages that spend the machine's time: ``produce`` (specs -> media) and ``compose`` (media -> episode).

Both hand work to the media ledger and *wait* for the worker, so they show real progress (jobs finished of jobs
needed) and are safe to re-run: ``produce`` skips every spec whose current asset was made from its current version,
and the ledger de-duplicates identical active jobs.

Phases (each waits for the one before, because a video starts from its keyframe):
    1  portraits, scene keyframes, music, theme song, sound effects, dialogue lines
    2  shot keyframes
    3  shot videos (first frame = the keyframe)
Params: ``tier``, ``skip`` (subject types not to make), ``only`` (spec ids: make just these - the confirmed
production plan, see ``workflow/plan.py``), ``shots`` (shot ids: make just what hangs on
these shots), ``force``.
A shot keyframe is composed from what the earlier phase made: the portraits of the characters in the shot and the
scene keyframe go in as reference images of an image-edit job (``[workflow] keyframe_from_references``), so the faces
and the place stay the ones that were approved instead of being re-imagined from words.
Progress messages are ``<i18n key>|<detail>``; clients translate the part before ``|``.
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from storyagent.compose.pacing import duration_window
from storyagent.compose.qc import run_qc
from storyagent.compose.timeline import AssetRef, Card, MusicCue, ShotInput, TimelineInput, build_timeline
from storyagent.config import ConfigError, Settings
from storyagent.domain import JobStatus, MediaKind, QualityTier
from storyagent.i18n import get_catalog
from storyagent.media.compliance import visible_marks
from storyagent.media.contracts import AssetRecord, JobRecord, MediaJob
from storyagent.media.ledger import Ledger, LedgerError
from storyagent.media.refs import IMAGE_KINDS
from storyagent.media.specs import SpecRecord, SpecStore, shot_id_of
from storyagent.media.tts import automatic_voice
from storyagent.story import StoryStore

from . import preflight
from .stages import Ctx, StageError, WorkflowCancelled
from .tiering import policy_from, video_shots
from .video_mode import prepare_video, shot_mode

PHASES: tuple[tuple[str, ...], ...] = (
    ("character.portrait", "scene.keyframe", "music.bgm", "music.theme_song", "shot.sfx",
     "dialogue.line"),
    ("shot.keyframe",),
    ("shot.video",),
)
SHOT_SUBJECTS = ("shot.keyframe", "shot.video", "shot.sfx", "dialogue.line")   # specs that hang on one shot
FAILED = {JobStatus.WORKFLOW_ERROR, JobStatus.TRANSPORT_ERROR, JobStatus.TIMEOUT, JobStatus.FAILED_VALIDATION}


def _ledger(ctx: Ctx) -> Ledger:
    ledger: Ledger = ctx.spec_store.ledger
    return ledger


_shot_id = shot_id_of


def current_asset(ledger: Ledger, spec: SpecRecord) -> AssetRecord | None:
    """The asset currently in this spec's slot. Every spec version is its own row, so after an edit the asset made
    from an older version is still the slot's current one - it stays in use (and counts as outdated, see
    ``up_to_date``) until a new asset replaces it."""
    return slot_asset(ledger, spec.project_id, spec.subject_type, spec.subject_id, spec.slot, spec.id)


def slot_asset(
    ledger: Ledger, project_id: int, subject_type: str, subject_id: str, slot: str, spec_id: str | None = None,
) -> AssetRecord | None:
    if subject_type in {"shot.keyframe", "shot.video"}:
        selected = ledger.db.conn.execute(
            "SELECT asset_id FROM asset_selections WHERE owner_type='shot' AND owner_id=? AND slot=?",
            (subject_id, subject_type)).fetchone()
        if selected:
            asset = ledger.get_asset(selected[0])
            if not asset.trashed_at:
                return asset
    if spec_id:
        rows = ledger.list_assets(project_id=project_id, spec_id=spec_id, current_only=True, limit=5)
        if rows:
            return rows[0]
    older = ledger.db.conn.execute(
        """SELECT a.id FROM media_assets a JOIN gen_specs s ON s.id = a.spec_id
           WHERE s.project_id=? AND s.subject_type=? AND s.subject_id=? AND s.slot=?
             AND a.is_current=1 AND a.trashed_at IS NULL ORDER BY s.version DESC, a.rowid DESC LIMIT 1""",
        (project_id, subject_type, subject_id, slot)).fetchone()
    return ledger.get_asset(older["id"]) if older else None


def allowed_models(settings: Settings, spec: SpecRecord) -> set[str]:
    """The models the project's pipeline plan allows for this spec: its own choice, else the plan's model for the kind
    (a shot keyframe may also come from the plan's image-edit model, which composes it from reference images)."""
    allowed: set[str] = set()
    try:
        allowed.add(spec.model_ref or settings.default_model(spec.kind.value).ref)
        if spec.subject_type == "shot.keyframe" and not spec.model_ref:
            allowed.add(settings.default_model(MediaKind.IMAGE_EDIT.value).ref)
    except ConfigError:
        pass
    if spec.subject_type == "shot.video" and not spec.model_ref:
        allowed.add(sound_video_model(settings))   # a clip that carries its own sound (project option video_with_sound)
        if spec.params.get("mode") == "a2v":
            allowed.add(settings.default_model(MediaKind.VIDEO_LIPSYNC.value).ref)
    return allowed


def up_to_date(ledger: Ledger, spec: SpecRecord, settings: Settings | None = None,
               *, video_with_sound: bool | None = None, end_keyframe: AssetRecord | None = None) -> bool:
    """Made from this version of the spec, and not older than what it was built on: a clip whose keyframe has been
    made again since is outdated even though its own spec did not change. With ``settings`` (the project's own, i.e.
    its pipeline plan) an asset made by a model the plan does not use - after the plan was changed - is outdated too;
    an imported file (no job) is never judged by its model. ``video_with_sound`` (the project's toggle) makes a clip
    built the other way - silent vs. carrying its own sound - outdated, so flipping the option re-makes the clips.
    ``end_keyframe`` is the keyframe a clip ends on (its tail join): if that was made again since, the clip is stale."""
    asset = current_asset(ledger, spec)
    if asset is not None and ledger.db.conn.execute(
        "SELECT 1 FROM asset_selections WHERE owner_type='shot' AND owner_id=? AND slot=? AND asset_id=?",
        (spec.subject_id, spec.subject_type, asset.id)).fetchone():
        return True
    if asset is None or (asset.spec_version or 0) < spec.version:
        return False
    for dep in spec.depends_on:
        base = slot_asset(ledger, spec.project_id, str(dep.get("subject_type", "")), str(dep.get("subject_id", "")),
                          str(dep.get("slot", "main")))
        if base is not None and base.created_at > asset.created_at:
            return False
    if end_keyframe is not None and end_keyframe.created_at > asset.created_at:
        return False
    if settings is not None and asset.job_id:
        try:
            made_by = ledger.get_job(asset.job_id).model_ref
        except LedgerError:
            return True
        allowed = allowed_models(settings, spec)
        if allowed and made_by and made_by not in allowed:
            return False
        if spec.subject_type == "shot.video" and video_with_sound is not None:
            try:
                wanted = settings.default_model(MediaKind.VIDEO_LIPSYNC.value).ref if spec.params.get("mode") == "a2v" \
                    else sound_video_model(settings) if video_with_sound else (
                    spec.model_ref or settings.default_model(spec.kind.value).ref)
            except ConfigError:
                wanted = ""
            if wanted and made_by != wanted:
                return False
    return True


def wait_for_jobs(
    ctx: Ctx, ledger: Ledger, jobs: list[JobRecord], on_progress: Callable[[int, int, int], None],
) -> list[JobRecord]:
    """Block until every job is terminal. Cancelling the run cancels the jobs that have not finished."""
    poll = float(ctx.settings.workflow.get("poll_seconds", 1.0))
    pending = {j.id for j in jobs}
    final: dict[str, JobRecord] = {}
    try:
        with ctx.media_wait(pending):
            while pending:
                if ctx.cancelled():
                    raise WorkflowCancelled()
                for jid in list(pending):
                    rec = ledger.get_job(jid)
                    if rec.status.is_terminal:
                        final[jid] = rec
                        pending.discard(jid)
                on_progress(len(final), len(jobs), sum(1 for j in final.values() if j.status in FAILED))
                if pending:
                    time.sleep(poll)
    except WorkflowCancelled:
        for jid in pending:
            ledger.request_cancel(jid)
        raise
    return [final[j.id] for j in jobs]


def default_voice_of(settings: Settings, project_settings: dict[str, Any] | None) -> str:
    """Voice for a character that has none: the project's own choice, else ``[workflow] default_voice``."""
    own = str((project_settings or {}).get("default_voice") or "").strip()
    return own or str(settings.workflow.get("default_voice", "")).strip()


def video_sound_of(project: dict[str, Any] | None) -> bool:
    return bool((project or {}).get("video_with_sound")) and not (project or {}).get("source_music")


def uses_original_music(project: dict[str, Any] | None, spec: SpecRecord) -> bool:
    return bool((project or {}).get("source_music")) and spec.kind.value.startswith("audio.")


def _end_frame(story: StoryStore, specs: SpecStore, ledger: Ledger, project_id: int, shot_id: int,
               first: AssetRecord, chain: bool = False) -> AssetRecord | None:
    """What keyframe this clip ends on. The shot's ``end_shot_id``: ``0`` = cut free (first frame only),
    ``>0`` = that shot's keyframe, ``None``/absent = the next shot in story order when ``chain`` (``[workflow]
    video_chain_end``), else cut free. Each shot is its own camera set-up, so ending a clip on the next shot's still
    makes the video model dissolve into another picture half way through (and change the clothes)."""
    shots = story.list_shots(project_id)
    mine = next((s for s in shots if s["id"] == shot_id), None)
    if mine is None:
        return None
    mode = mine.get("end_shot_id")
    if mode == 0:
        return None
    if mode and mode > 0:
        target = mode
    elif not chain:
        return None
    else:
        order = [s["id"] for s in shots]
        idx = order.index(shot_id) if shot_id in order else -1
        target = order[idx + 1] if 0 <= idx < len(order) - 1 else None
    if target is None or target == shot_id:
        return None
    k = specs.current(project_id, "shot.keyframe", str(target))
    end = current_asset(ledger, k) if k else None
    return end if end is not None and end.id != first.id else None


def _only(ctx: Ctx, specs: list[SpecRecord]) -> set[str]:
    """The spec ids a run is limited to (empty: everything): ``only`` as given, plus every spec that hangs on a shot
    named in ``shots`` (a list of shot ids)."""
    only = {str(x) for x in ctx.params.get("only", [])}
    chosen = {str(x) for x in ctx.params.get("shots", [])}
    if chosen:
        only |= {s.id for s in specs if s.subject_type in SHOT_SUBJECTS and s.subject_id.partition("#")[0] in chosen}
        if not only:
            raise StageError("needs_stage", "none of the chosen shots has a spec", stage="specs")
    return only


def _has_old_card(shot: dict[str, Any]) -> bool:
    """The shot has a card, but one from before the plain image paragraph existed."""
    card: dict[str, Any] = (shot.get("render_payload") or {}).get("detail") or {}
    return bool(card) and not card.get("image_prompt")


def _plan_phase(
    ctx: Ctx, ledger: Ledger, specs: list[SpecRecord], types: tuple[str, ...], skipped: list[dict[str, Any]],
    tier: QualityTier, counts: dict[str, int],
) -> list[tuple[SpecRecord, MediaJob]]:
    store: SpecStore = ctx.spec_store
    out: list[tuple[SpecRecord, MediaJob]] = []
    default_voice = default_voice_of(ctx.settings, ctx.project.settings)
    picks = video_picks(ctx.settings, ctx.store, ledger, ctx.pid, ctx.project.settings, tier)
    skip = {str(x) for x in ctx.params.get("skip", [])}      # e.g. ["shot.video"]: stills only
    only = _only(ctx, specs)                                 # the confirmed plan / the chosen shots
    shots_now = ctx.store.list_shots(ctx.pid)
    live_shots = {str(sh["id"]) for sh in shots_now}
    # a shot card without the plain image paragraph (written before it existed) would draw faces, expressions and
    # clothes from nothing: such a shot waits until the script stage has written its card again
    old_cards = {str(sh["id"]) for sh in shots_now if _has_old_card(sh)}
    for spec in specs:
        if spec.subject_type not in types or spec.subject_type in skip or (only and spec.id not in only):
            continue
        if uses_original_music(ctx.project.settings, spec):
            skipped.append({"subject": spec.subject_type, "id": spec.subject_id, "reason": "source_music"})
            continue
        if spec.subject_type in SHOT_SUBJECTS and spec.subject_id.partition("#")[0] not in live_shots:
            # a re-plan removed this shot: its old spec stays as history but there is nothing to make
            skipped.append({"subject": spec.subject_type, "id": spec.subject_id, "reason": "shot_gone"})
            continue
        if spec.subject_type == "dialogue.line" and not ctx.settings.workflow.get("narration_voiced", True):
            shot_id, _, line_index = spec.subject_id.partition("#")
            shot = ctx.store.get_shot(int(shot_id))
            lines = shot.get("dialogue") or []
            labels = {str(x).lower() for x in ctx.settings.workflow.get("non_character_speakers", [])}
            if line_index.isdigit() and int(line_index) < len(lines) \
                    and str(lines[int(line_index)].get("character", "")).lower() in labels:
                skipped.append({"subject": spec.subject_type, "id": spec.subject_id, "reason": "not_voiced"})
                continue
        # a clip is also stale when the keyframe its tail joins has been re-made since
        end_keyframe: AssetRecord | None = None
        if spec.subject_type == "shot.video":
            key = store.current(spec.project_id, "shot.keyframe", spec.subject_id)
            first = current_asset(ledger, key) if key else None
            if first is not None:
                end_keyframe = _end_frame(ctx.store, store, ledger, ctx.pid, int(spec.subject_id), first)
        if up_to_date(ledger, spec, ctx.settings,
                       video_with_sound=video_sound_of(ctx.project.settings),
                       end_keyframe=end_keyframe) \
                and not ctx.force():
            counts["reused"] += 1
            continue
        if spec.subject_type in ("shot.keyframe", "shot.video") and spec.subject_id in old_cards:
            skipped.append({"subject": spec.subject_type, "id": spec.subject_id, "reason": "old_card"})
            continue
        if spec.subject_type == "shot.video" and spec.subject_id not in picks and spec.id not in only \
                and spec.params.get("mode") not in {"t2v", "i2v", "a2v"}:
            skipped.append({"subject": spec.subject_type, "id": spec.subject_id, "reason": "still"})
            continue
        try:
            ctx.settings.model(spec.model_ref) if spec.model_ref else ctx.settings.default_model(spec.kind.value)
        except ConfigError:
            skipped.append({"subject": spec.subject_type, "id": spec.subject_id, "reason": "no_model",
                            "kind": spec.kind.value})
            continue
        extra: dict[str, Any] = {}
        if spec.subject_type == "dialogue.line" and not spec.params.get("voice_ref"):
            if not default_voice and not automatic_voice(ctx.settings, spec.model_ref, spec.params):
                skipped.append({"subject": spec.subject_type, "id": spec.subject_id, "reason": "no_voice"})
                continue
            if default_voice:
                extra["voice_ref"] = default_voice
        if spec.subject_type == "shot.video":
            shot = ctx.store.get_shot(int(spec.subject_id))
            mode = shot_mode(shot["render_payload"], spec.params)
            if mode == "t2v":
                job = store.build_job(spec, tier=tier, seed=spec.seed, shot_id=_shot_id(spec),
                                      extra_inputs={"refs": []})
                out.append((spec, prepare_video(ctx.settings, job, shot["render_payload"], None, ctx.project.settings)))
                continue
            key = store.current(spec.project_id, "shot.keyframe", spec.subject_id)
            frame = current_asset(ledger, key) if key else None
            if frame is None:
                skipped.append({"subject": spec.subject_type, "id": spec.subject_id, "reason": "no_keyframe"})
                continue
            end = _end_frame(ctx.store, store, ledger, ctx.pid, int(spec.subject_id), frame,
                             chain=bool(ctx.settings.workflow.get("video_chain_end", False)))
            model = (ctx.settings.model(spec.model_ref) if spec.model_ref
                     else ctx.settings.default_model(spec.kind.value))
            if video_sound_of(ctx.project.settings) and mode != "a2v":
                model = ctx.settings.model(sound_video_model(ledger.settings_for(spec.project_id)))
            if model.provider == "h3":
                # h3 reads the first ref image as the first frame and inputs.last_frame as the end frame.
                extra["refs"] = [f"asset:{frame.id}"]
                if end:
                    extra["last_frame"] = f"asset:{end.id}"
            else:
                # phosphene takes start_image / end_image (or the generic image role for i2v).
                refs: list[Any] = [{"role": "image", "path": f"asset:{frame.id}"}]
                if end:
                    refs.append({"role": "end_image", "path": f"asset:{end.id}"})
                extra["refs"] = refs
        job = store.build_job(spec, tier=tier, seed=spec.seed, shot_id=_shot_id(spec), extra_inputs=extra)
        if spec.subject_type == "shot.video":
            shot = ctx.store.get_shot(int(spec.subject_id))
            key = store.current(spec.project_id, "shot.keyframe", spec.subject_id)
            frame = current_asset(ledger, key) if key else None
            job = prepare_video(ctx.settings, job, shot["render_payload"], frame, ctx.project.settings)
            if job.kind is not MediaKind.VIDEO_LIPSYNC and video_sound_of(ctx.project.settings):
                job = shot_with_sound(store, spec, job, sound_video_model(ledger.settings_for(spec.project_id)))
        if spec.subject_type == "shot.keyframe":
            job = keyframe_from_references(ctx, ledger, spec, job)
        out.append((spec, job))
    return out


SOUND_VIDEO_MODEL = "ltx-2.5-av"      # only the fallback: the project's plan (or its own pick) names the model


def sound_video_model(settings: Settings) -> str:
    """The model that makes a clip carrying its own sound: the project's ``video.av`` model (its plan, or what the
    pipeline panel picked - e.g. H3), else the built-in LTX one."""
    try:
        return settings.default_model(MediaKind.VIDEO_AV.value).ref
    except ConfigError:
        return SOUND_VIDEO_MODEL


def shot_with_sound(store: SpecStore, spec: SpecRecord, job: MediaJob, model_ref: str = SOUND_VIDEO_MODEL) -> MediaJob:
    """The clip carries its own sound, so the separate TTS pass is not needed (LTX-2.5-av speaks the shot's lines;
    a model without speech, like H3, only makes the room sound). The model is the project's ``video.av`` one."""
    lines = [str(line.text_payload) for line in store.list_current(spec.project_id, "dialogue.line")
             if line.subject_id.split("#")[0] == str(spec.subject_id) and line.text_payload]
    return MediaJob(**{
        **job.__dict__,
        "kind": MediaKind.VIDEO_AV,
        "model_ref": model_ref,
        "inputs": {**job.inputs, "text": " ".join(lines)},
    })


def compose_keyframe(
    settings: Settings, story: StoryStore, spec_store: SpecStore, ledger: Ledger, spec: SpecRecord, job: MediaJob,
) -> MediaJob:
    """Compose the shot from the approved portraits and the scene image: an image-edit job whose reference images are
    the current assets of the specs this keyframe depends on. Without any (or switched off), the job stays as it was."""
    modes = scene_modes(story, spec.project_id)
    if not compose_wanted(settings, modes, spec) or spec.kind is not MediaKind.IMAGE_GENERATE:
        return job
    refs: list[str] = []
    scenes: list[str] = []
    people: list[str] = []
    for dep in spec.depends_on:
        if dep.get("subject_type") not in ("character.portrait", "scene.keyframe"):
            continue
        found = spec_store.current(spec.project_id, str(dep["subject_type"]), str(dep["subject_id"]),
                                       str(dep.get("slot", "main")))
        asset = current_asset(ledger, found) if found else None
        if asset is not None:
            refs.append(f"asset:{asset.id}")
            (scenes if dep["subject_type"] == "scene.keyframe" else people).append(f"asset:{asset.id}")
    if not refs:
        return job
    model = _edit_model_for(settings, spec)
    if model is None:
        return job
    try:
        most = int(model.extra.get("max_people") or 0)
    except (TypeError, ValueError):
        most = 0
    in_frame = sum(1 for dep in spec.depends_on if dep.get("subject_type") == "character.portrait")
    if most and in_frame > most:      # an edit model that places one person at a time: the plan's own image model
        return job                    # draws the whole shot from the prompt and its fixed look text instead
    if model.extra.get("ref_order") == "scene_first":   # e.g. Krea 2 Identity Edit: image 1 = scene, image 2 = person
        refs = [*scenes, *people]
    inputs = {**job.inputs, "refs": [*refs, *job.inputs.get("refs", [])]}
    template = str(model.extra.get("edit_template") or "")   # the edit model's own wording, e.g. its scale rules
    if "{prompt}" in template and str(inputs.get("prompt", "")).strip():
        inputs["prompt"] = template.replace("{prompt}", str(inputs["prompt"]).strip())
    # the edit model has its own parameter defaults (tier layers resolve in the worker from model_ref and tier)
    return MediaJob(**{**job.__dict__, "kind": MediaKind.IMAGE_EDIT, "model_ref": model.ref, "inputs": inputs})


# Seconds per job when the ledger has no history for the model yet (only used to shape the progress bar and the plan).
# image.edit (a keyframe composed from reference images) was measured at about 11 minutes, plain generation at 1.5.
FALLBACK_SECONDS = {"image": 45.0, "image.edit": 600.0, "video": 240.0, "audio.tts": 12.0, "audio.music": 90.0,
                    "audio.sfx": 20.0}

def keyframe_from_references(ctx: Ctx, ledger: Ledger, spec: SpecRecord, job: MediaJob) -> MediaJob:
    return compose_keyframe(ctx.settings, ctx.store, ctx.spec_store, ledger, spec, job)


def job_preparer(
    settings: Settings, story: StoryStore, spec_store: SpecStore, ledger: Ledger,
    project_settings: dict[str, Any] | None = None,
) -> Callable[[SpecRecord, MediaJob], MediaJob]:
    """What ``produce`` adds to a job beyond its spec, for a job queued by hand (the Create tab, ``spec regenerate``):
    a keyframe is composed from the portraits and the scene image, a clip starts from its keyframe, a line without a
    voice gets the default voice. A clip whose keyframe is not made yet stays a text-only clip."""

    def prepare(spec: SpecRecord, job: MediaJob) -> MediaJob:
        if spec.subject_type == "shot.keyframe":
            return compose_keyframe(settings, story, spec_store, ledger, spec, job)
        if spec.subject_type == "shot.video":
            # Imported/standalone specs may use a semantic subject (e.g. a pack's stable key).
            # A real shot association is authoritative; an unassociated spec remains standalone.
            shot_id = job.shot_id or (int(spec.subject_id) if spec.subject_id.isdecimal() else None)
            shot = story.get_shot(shot_id) if shot_id is not None else {"render_payload": {}}
            key = spec_store.current(spec.project_id, "shot.keyframe", spec.subject_id)
            frame = current_asset(ledger, key) if key else None
            mode = shot_mode(shot["render_payload"], spec.params)
            if mode in {"t2v", "a2v"}:
                return prepare_video(settings, job, shot["render_payload"], frame, project_settings or {})
            if frame is None:
                return job
            job = MediaJob(**{**job.__dict__, "inputs": {**job.inputs, "refs": [f"asset:{frame.id}"]}})
            return shot_with_sound(spec_store, spec, job) if video_sound_of(project_settings) else job
        if spec.subject_type == "dialogue.line" and not spec.params.get("voice_ref"):
            voice = default_voice_of(settings, project_settings)
            if voice:
                return MediaJob(**{**job.__dict__, "inputs": {**job.inputs, "voice_ref": voice}})
        return job

    return prepare


def fallback_seconds(settings: Settings, model_ref: str, kind: str) -> float:
    """Seconds per job to assume without history: the model's own ``est_seconds`` (models.toml) if it states one, else
    the kind's figure above."""
    try:
        own = float(settings.model(model_ref).extra.get("est_seconds", 0) or 0)
    except (ConfigError, TypeError, ValueError):
        own = 0.0
    return own or float(FALLBACK_SECONDS.get(kind) or FALLBACK_SECONDS.get(kind.split(".")[0], 30.0))


def scene_modes(store: StoryStore, project_id: int) -> dict[str, str]:
    """``keyframe_mode`` of every location, by the id its scene-keyframe spec carries as subject."""
    return {str(loc["id"]): str(loc.get("keyframe_mode") or "auto") for loc in store.list_locations(project_id)}


def compose_wanted(settings: Settings, modes: dict[str, str], spec: SpecRecord) -> bool:
    """Whether this shot keyframe is composed from reference images: the mode of its location when set, else the
    project default."""
    for dep in spec.depends_on:
        mode = modes.get(str(dep.get("subject_id"))) if dep.get("subject_type") == "scene.keyframe" else None
        if mode in ("compose", "text"):
            return mode == "compose"
    return bool(settings.workflow.get("keyframe_from_references", True))


def _edit_model_for(settings: Settings, spec: SpecRecord) -> Any:
    """Resolve the image.edit model for a shot keyframe: explicit edit model, else ``sfw_edit_model`` /
    ``adult_edit_model`` when the shot was routed to ``sfw_image_model`` / ``adult_image_model``, else the plan's
    default ``image.edit`` model."""
    try:
        if spec.model_ref:
            own = settings.model(spec.model_ref)
            if own.kind == MediaKind.IMAGE_EDIT.value:
                return own
            sfw = str(settings.workflow.get("sfw_image_model") or "")
            sfw_edit = str(settings.workflow.get("sfw_edit_model") or "")
            if sfw and sfw_edit and spec.model_ref == sfw:
                return settings.model(sfw_edit)
            adult = str(settings.workflow.get("adult_image_model") or "")
            adult_edit = str(settings.workflow.get("adult_edit_model") or "")
            if adult and adult_edit and spec.model_ref == adult:
                return settings.model(adult_edit)
        return settings.default_model(MediaKind.IMAGE_EDIT.value)
    except ConfigError:
        return None


def keyframe_edit_model(settings: Settings, spec: SpecRecord, modes: dict[str, str]) -> str:
    """The image-edit model a shot keyframe will be composed with (``""`` = it is generated from words alone). Mirrors
    ``keyframe_from_references`` without needing the portraits to exist yet, so the plan can state the real cost."""
    if (spec.subject_type != "shot.keyframe" or spec.kind is not MediaKind.IMAGE_GENERATE
            or not compose_wanted(settings, modes, spec)):
        return ""
    if not any(d.get("subject_type") in ("character.portrait", "scene.keyframe") for d in spec.depends_on):
        return ""
    model = _edit_model_for(settings, spec)
    if model is None:
        return ""
    try:
        most = int(model.extra.get("max_people") or 0)
    except (TypeError, ValueError):
        most = 0
    if most and sum(1 for d in spec.depends_on if d.get("subject_type") == "character.portrait") > most:
        return ""                     # more people than the edit model places: the picture model draws the shot
    return model.ref


def reference_uses(settings: Settings, specs: Sequence[SpecRecord], modes: dict[str, str],
                   names: Mapping[tuple[str, str], str] | None = None) -> list[preflight.RefUse]:
    """Every picture among ``specs`` that will carry reference images, with the model that will make it and how many:
    the spec's own (the pictures a person uploaded for a character or a place), and for a shot keyframe composed from
    references also the portraits and the scene image it depends on (they need not exist yet)."""
    out: list[preflight.RefUse] = []
    for spec in specs:
        if spec.kind.value not in IMAGE_KINDS:
            continue
        kind, count = spec.kind.value, len(spec.refs)
        edit_ref = keyframe_edit_model(settings, spec, modes)
        if edit_ref:
            kind = MediaKind.IMAGE_EDIT.value
            count += sum(1 for d in spec.depends_on
                         if d.get("subject_type") in ("character.portrait", "scene.keyframe"))
        try:
            model_ref = edit_ref or spec.model_ref or settings.default_model(kind).ref
        except ConfigError:
            continue
        if count:
            out.append(preflight.RefUse(spec.id, spec.subject_type, kind, model_ref, count,
                                        (names or {}).get((spec.subject_type, spec.subject_id), "")))
    return out


def uploaded_reference_uses(settings: Settings, characters: Sequence[Mapping[str, Any]]) -> list[preflight.RefUse]:
    """Before the story has specs: the portraits of the people that have uploaded pictures, as they will be made."""
    try:
        model_ref = settings.default_model(MediaKind.IMAGE_GENERATE.value).ref
    except ConfigError:
        return []
    return [preflight.RefUse(f"character:{c['id']}", "character.portrait", MediaKind.IMAGE_GENERATE.value, model_ref,
                             len(c.get("ref_images") or []), str(c["name"]))
            for c in characters if c.get("ref_images")]


def planned_jobs(ctx: Ctx, ledger: Ledger, specs: list[SpecRecord], tier: QualityTier
                 ) -> list[tuple[SpecRecord, MediaJob]]:
    """The jobs ``produce`` would queue as things stand, every phase, without queueing them. A clip whose keyframe
    does not exist yet is not among them, and a shot keyframe is only when it can be built the way it will be made
    (composed from portraits that exist, or drawn from words)."""
    modes = scene_modes(ctx.store, ctx.pid)
    out: list[tuple[SpecRecord, MediaJob]] = []
    for phase in PHASES:
        for spec, job in _plan_phase(ctx, ledger, specs, phase, [], tier, {"reused": 0}):
            composed = bool(keyframe_edit_model(ctx.settings, spec, modes))
            if spec.subject_type == "shot.keyframe" and composed != (job.kind is MediaKind.IMAGE_EDIT):
                continue
            out.append((spec, job))
    return out


def inputs_fit(ctx: Ctx, ledger: Ledger, registry: Any, todo: Sequence[SpecRecord], tier: QualityTier, *,
               down: Collection[str] = ()) -> list[preflight.Finding]:
    """Whether what is about to be made fits the models that will make it: the reference images against what each
    model states it takes, then every job that can be built now against the worker's own gate (see
    ``preflight.check_references`` / ``check_jobs``). ``down``: providers already found not ready."""
    names = {("character.portrait", str(c["id"])): str(c["name"]) for c in ctx.store.list_characters(ctx.pid)}
    uses = reference_uses(ctx.settings, todo, scene_modes(ctx.store, ctx.pid), names)
    found, refused = preflight.check_references(ctx.settings, registry, uses)
    wanted = {s.id for s in todo} - refused
    jobs = [(s, j) for s, j in planned_jobs(ctx, ledger, ctx.spec_store.list_current(ctx.pid), tier) if s.id in wanted]
    return found + preflight.check_jobs(ledger.settings, ctx.db, ledger, registry, jobs,
                                        project_settings=ctx.project.settings, project_rating=ctx.project.rating,
                                        skip_providers=down)


def clip_seconds(settings: Settings, ledger: Ledger, tier: QualityTier) -> float:
    """What one video clip is expected to cost on this machine (measured when there is history)."""
    try:
        ref = settings.default_model("video.generate").ref
    except ConfigError:
        return FALLBACK_SECONDS["video"]
    return float(ledger.estimate_seconds(ref, tier.value) or FALLBACK_SECONDS["video"])


def video_picks(
    settings: Settings, store: StoryStore, ledger: Ledger, project_id: int, project_settings: dict[str, Any] | None,
    tier: QualityTier,
) -> set[str]:
    """Shot ids (as spec subject ids) that get a video clip under the tiering policy and the creator's overrides."""
    episodes: dict[int, list[dict[str, Any]]] = {}
    for shot in store.list_shots(project_id):
        episodes.setdefault(shot["episode_id"], []).append(shot)
    policy = policy_from(settings.workflow, project_settings, clip_seconds(settings, ledger, tier))
    return {str(i) for i in video_shots(episodes, policy)}


def to_make(ctx: Ctx, ledger: Ledger, specs: list[SpecRecord], tier: QualityTier) -> list[SpecRecord]:
    """The specs this run will turn into media: asked for (``only``/``shots``/``skip``), picked for a clip, and not
    already made from their current version."""
    out: list[SpecRecord] = []
    skip = {str(x) for x in ctx.params.get("skip", [])}
    only = _only(ctx, specs)
    picks = video_picks(ctx.settings, ctx.store, ledger, ctx.pid, ctx.project.settings, tier)
    for spec in specs:
        if spec.subject_type in skip or not any(spec.subject_type in p for p in PHASES):
            continue
        if uses_original_music(ctx.project.settings, spec):
            continue
        if only and spec.id not in only:
            continue
        if spec.subject_type == "shot.video" and spec.subject_id not in picks and spec.id not in only:
            continue
        end_keyframe: AssetRecord | None = None
        if spec.subject_type == "shot.video":
            key = ctx.spec_store.current(ctx.pid, "shot.keyframe", spec.subject_id)
            first = current_asset(ledger, key) if key else None
            if first is not None:
                end_keyframe = _end_frame(ctx.store, ctx.spec_store, ledger, ctx.pid, int(spec.subject_id), first)
        if up_to_date(ledger, spec, ctx.settings,
                       video_with_sound=video_sound_of(ctx.project.settings),
                       end_keyframe=end_keyframe) \
                and not ctx.force():
            continue
        out.append(spec)
    return out


def _expected_seconds(ctx: Ctx, ledger: Ledger, todo: list[SpecRecord], tier: QualityTier) -> float:
    total = 0.0
    modes = scene_modes(ctx.store, ctx.pid)
    for spec in todo:
        kind = spec.kind.value
        edit_ref = keyframe_edit_model(ctx.settings, spec, modes)
        try:
            model_ref = edit_ref or spec.model_ref or ctx.settings.default_model(spec.kind.value).ref
        except ConfigError:
            continue
        if edit_ref:
            kind = MediaKind.IMAGE_EDIT.value
        known = ledger.estimate_seconds(model_ref, tier.value)
        total += float(known or fallback_seconds(ctx.settings, model_ref, kind))
    return total


def give_voices(ctx: Ctx, ledger: Ledger) -> dict[str, list[str]]:
    """A run that goes all the way to the film (``full``, or ``auto_voices``): a person without a voice gets one from
    the library (by gender, one each, consent-flagged only; see ``voices.auto_assign``) and it is put on their lines,
    so the film is spoken and not only subtitled. A voice somebody chose is never changed."""
    if not ctx.params.get("auto_voices", ctx.params.get("full")):
        return {}
    from storyagent import voices
    from storyagent.media.library import Library

    done = voices.auto_assign(ctx.store, Library(ctx.db, ctx.settings, ledger), ctx.spec_store, ctx.pid,
                              adults_only=ctx.settings.content.policy(ctx.project.rating).gates)
    return {"voices_given": [a.character for a in done.assigned],
            "voices_missing": [a.character for a in done.unresolved]}


def produce(ctx: Ctx) -> dict[str, Any]:
    ledger = _ledger(ctx)
    tier = QualityTier(str(ctx.params.get("tier") or ctx.settings.workflow.get("tier", "draft")))
    voices = give_voices(ctx, ledger)
    specs = ctx.spec_store.list_current(ctx.pid)
    skipped: list[dict[str, Any]] = []
    made = failed = 0
    counts = {"reused": 0}
    failures: list[dict[str, Any]] = []
    only = _only(ctx, specs)
    total_planned = sum(1 for s in specs if any(s.subject_type in p for p in PHASES) and (not only or s.id in only))
    todo = to_make(ctx, ledger, specs, tier)
    if ctx.adapters is not None and todo and not ctx.params.get("skip_preflight"):
        # a service that is not running is found before the first job, not as one failed job per shot
        found = preflight.check_media(ctx.settings, ctx.adapters, todo, ctx.project.settings, compose=False,
                                      tools=preflight.tool_states(ctx.settings))
        found += inputs_fit(
            ctx, ledger, ctx.adapters, todo, tier,
            down={f.subject for f in found if f.level == preflight.BLOCK or f.code == "service_down"})
        stopped = preflight.blocking(found)
        if stopped:
            raise StageError("not_ready", "; ".join(f"{f.subject}: {f.code} {f.detail}".strip() for f in stopped),
                             services=", ".join(sorted({f.subject for f in stopped})),
                             findings=[f.to_dict() for f in stopped])
    ctx.hint_weight(_expected_seconds(ctx, ledger, todo, tier))
    ctx.step(0, max(total_planned, 1), "")
    done_before = 0
    for number, phase in enumerate(PHASES, 1):
        plan = _plan_phase(ctx, ledger, specs, phase, skipped, tier, counts)
        if not plan:
            continue
        jobs: list[JobRecord] = []
        for _spec, job in plan:
            rec, _ = ledger.enqueue(job, ctx.project.settings)
            jobs.append(rec)
        label = f"workflow.progress.phase.{number}|({len(plan)})"

        def report(done: int, n: int, bad: int, base: int = done_before, text: str = label) -> None:
            ctx.step(base + done, max(total_planned, base + n), text)

        results = wait_for_jobs(ctx, ledger, jobs, report)
        for (spec, _), rec in zip(plan, results, strict=True):
            if rec.status is JobStatus.COMPLETED:
                made += 1
            elif rec.status is not JobStatus.CANCELLED:
                failed += 1
                failures.append({"subject": spec.subject_type, "id": spec.subject_id, "code": rec.error_code,
                                 "message": rec.error_message})
        done_before += len(plan)
    ctx.step(total_planned, max(total_planned, 1), "")
    summary = {"made": made, "reused": counts["reused"], "failed": failed, "skipped": len(skipped), "tier": tier.value,
               "failures": failures[:20], "skipped_detail": skipped[:40], **voices}
    if failed:
        raise StageError("produce_failed", f"{failed} media jobs failed", count=failed, summary=summary)
    return summary


def _asset_ref(a: AssetRecord | None, kind: str) -> AssetRef | None:
    return AssetRef(a.id, kind, a.duration_sec) if a else None


def edit_options(ctx: Ctx) -> dict[str, Any]:
    """Cards and fades: ``delivery.toml [edit]`` < the project's ``settings.edit`` < the run's ``edit`` parameter."""
    out = dict(ctx.settings.delivery.get("edit", {}))
    for layer in (ctx.project.settings.get("edit"), ctx.params.get("edit")):
        if isinstance(layer, dict):
            out.update(layer)
    return out


def episode_cards(ctx: Ctx, episode: int, opts: dict[str, Any]) -> tuple[list[Card], list[Card]]:
    """(cards before the story, cards after it) for this episode, in the project's content language."""
    tr = get_catalog(ctx.project.content_language).t
    eps = {e["number"]: e for e in ctx.store.list_episodes(ctx.pid)}
    me, before, after = eps.get(episode), eps.get(episode - 1), eps.get(episode + 1)
    intro: list[Card] = []
    outro: list[Card] = []
    if opts.get("recap_card") and before and str(before["summary"]).strip():
        intro.append(Card("recap", (tr("compose.card.recap"), str(before["summary"]).strip()[:240]),
                          float(opts.get("recap_sec", 3.5))))
    if opts.get("title_card") and me:
        heading = tr("compose.card.episode", season=me["season"], n=me["number_in_season"])
        intro.append(Card("title", (ctx.project.name, f"{heading} {me['title']}".strip()),
                          float(opts.get("title_sec", 2.0))))
    if opts.get("next_card"):
        lines = [tr("compose.card.next")]
        if after and str(after["title"]).strip():
            lines.append(tr("compose.card.next_title", title=str(after["title"]).strip()))
        outro.append(Card("next", tuple(lines), float(opts.get("next_sec", 2.5))))
    return intro, outro


_SCENE_REF = re.compile(r"^(?:ep\d+_)?act(\d+)_scene(\d+)$")


def episode_music(ctx: Ctx, episode: int) -> list[MusicCue]:
    """The music beds of this episode in story order: each plays from the scene it was written for until the next one.
    A bed written for no scene of this episode is only used when the episode has none of its own."""
    ledger, store = _ledger(ctx), ctx.spec_store
    prefix = f"ep{episode:02d}_"
    beds = [m for m in ctx.store.list_music(ctx.pid) if m["kind"] == "bgm"]
    own = [m for m in beds if str(m["scene_ref"]).startswith(prefix)]
    out: list[tuple[tuple[int, int], MusicCue]] = []
    for m in own or beds:
        spec = store.current(ctx.pid, "music.bgm", str(m["id"]))
        asset = _asset_ref(current_asset(ledger, spec) if spec else None, "audio.music")
        if asset is None:
            continue
        found = _SCENE_REF.match(str(m["scene_ref"]))
        act, scene = (int(found.group(1)), int(found.group(2))) if found else (0, 0)
        out.append(((act, scene), MusicCue(asset, f"{act}.{scene}" if found else "")))
        if not own:
            break                               # no cue belongs to this episode: one bed, from the start
    out.sort(key=lambda x: x[0])
    return [cue for _, cue in out]


def build_episode_timeline(ctx: Ctx, episode: int) -> dict[str, Any]:
    ledger, store = _ledger(ctx), ctx.spec_store
    original = None
    if source := ctx.project.settings.get("source_music"):
        original = ledger.get_asset(str(source)[6:])
        if original.project_id != ctx.pid or original.trashed_at or not original.duration_sec:
            raise StageError("compose_failed", "original soundtrack is unavailable")
    ep = next((e for e in ctx.store.list_episodes(ctx.pid) if e["number"] == episode), None)
    if ep is None:
        raise StageError("needs_stage", "run the shotplan stage first", stage="shotplan")
    shots = ctx.store.list_shots(ctx.pid, ep["id"])
    if not shots:
        raise StageError("needs_stage", "run the shotplan stage first", stage="shotplan")
    picked = {str(x) for x in ctx.params.get("shots", [])}       # a cut of chosen shots, in story order
    if picked:
        shots = [s for s in shots if str(s["id"]) in picked]
        if not shots:
            raise StageError("needs_stage", "none of the chosen shots exists", stage="shotplan")
    inputs: list[ShotInput] = []
    for shot in shots:
        sid = str(shot["id"])
        vspec, kspec = store.current(ctx.pid, "shot.video", sid), store.current(ctx.pid, "shot.keyframe", sid)
        clip = current_asset(ledger, vspec) if vspec else None
        clip_kind = str(clip.kind) if clip is not None else "video.generate"
        lines = []
        for idx, line in enumerate(shot["dialogue"]):
            dspec = store.current(ctx.pid, "dialogue.line", f"{sid}#{idx}")
            speech = _asset_ref(current_asset(ledger, dspec) if dspec else None, "audio.tts")
            lines.append((str(line.get("line", "")), speech))
        effects = []
        for idx in range(len((shot["render_payload"].get("audio") or {}).get("sfx_cues", []))):
            espec = store.current(ctx.pid, "shot.sfx", f"{sid}#{idx}")
            effect = _asset_ref(current_asset(ledger, espec) if espec else None, "audio.sfx")
            if effect:
                effects.append((effect, 0.0))                       # an effect starts with its shot
        camera = (shot["render_payload"] or {}).get("camera", {})
        planned = float(camera.get("duration_sec", 3.0))
        inputs.append(ShotInput(
            shot_id=shot["id"], label=f"{shot['act_number']}.{shot['scene_number']}.{shot['shot_number']}",
            planned_sec=planned,
            video=_asset_ref(clip, clip_kind),
            video_audio=clip_kind in {"video.av", "video.lipsync"},
            image=_asset_ref(current_asset(ledger, kspec) if kspec else None, "image.generate"),
            lines=lines, sfx=effects, narration=str(shot.get("narration", "")),
            scene=f"{shot['act_number']}.{shot['scene_number']}",
        ))
    bgm, music_cues = None, episode_music(ctx, episode)
    if len(music_cues) == 1:
        bgm, music_cues = music_cues[0].asset, []
    profile = ctx.settings.delivery_profile(ctx.project.delivery_profile)
    label, metadata = compliance_marks(ctx)
    opts = edit_options(ctx)
    intro, outro = episode_cards(ctx, episode, opts)
    return build_timeline(TimelineInput(
        inputs, profile, ctx.settings.delivery["mix"], ctx.settings.delivery["subtitles"], bgm=bgm,
        title=ctx.project.name, label=label, metadata=metadata, intro_cards=intro, outro_cards=outro,
        scene_fade_sec=float(opts.get("scene_fade_sec", 0) or 0), music_cues=music_cues,
        dissolve_sec=float(opts.get("dissolve_sec", 0) or 0), j_cut_sec=float(opts.get("j_cut_sec", 0) or 0),
        l_cut_sec=float(opts.get("l_cut_sec", 0) or 0), source_music=_asset_ref(original, "audio.music")))


def compliance_marks(ctx: Ctx) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """The visible AIGC label and the container metadata this project asks for (none when compliance is off)."""
    return visible_marks(ctx.settings, ctx.project.settings, ctx.project.content_language, ctx.project.name)


def compose(ctx: Ctx) -> dict[str, Any]:
    ledger = _ledger(ctx)
    episode = int(ctx.params.get("episode") or 1)
    ctx.step(0, 1, "workflow.progress.timeline|")
    timeline = build_episode_timeline(ctx, episode)
    if not timeline["segments"]:
        raise StageError("needs_stage", "nothing to assemble", stage="shotplan")
    job = MediaJob(kind=MediaKind.COMPOSE_ASSEMBLE, inputs={"timeline": timeline}, project_id=ctx.pid,
                   slot=f"episode_{episode:02d}", tier=QualityTier.FINAL,
                   params={"burn_subtitles": bool(ctx.params.get("burn_subtitles", True))})
    rec, _ = ledger.enqueue(job, ctx.project.settings)

    def report(done: int, total: int, bad: int) -> None:
        live = ledger.get_job(rec.id)
        ctx.step(int(live.progress * 100), 100, f"workflow.progress.assembling|{live.progress_msg}")

    final = wait_for_jobs(ctx, ledger, [rec], report)[0]
    if final.status is not JobStatus.COMPLETED:
        raise StageError("compose_failed", final.error_message or "assemble failed", job_error=final.error_code or "")
    assets = ledger.list_assets(project_id=ctx.pid, kind=MediaKind.COMPOSE_ASSEMBLE.value, current_only=True)
    episode_asset = next((a for a in assets if a.job_id == rec.id and a.slot == job.slot), None)
    ctx.step(90, 100, "workflow.progress.qc|")
    profile = dict(ctx.settings.delivery_profile(ctx.project.delivery_profile))
    target = ctx.target_sec()
    if target:                    # an explicit target replaces the profile's length range
        profile["min_episode_sec"], profile["max_episode_sec"] = duration_window(
            target, float(ctx.settings.delivery["pacing"]["tolerance"]))
    qc = run_qc(ctx.settings, ctx.settings.home / episode_asset.path, profile, timeline["segments"]) \
        if episode_asset else None
    ctx.step(100, 100, "")
    return {"episode": episode, "asset_id": episode_asset.id if episode_asset else None, "job_id": rec.id,
            "duration_sec": timeline["total_sec"], "shots": len(timeline["segments"]),
            "warnings": timeline["warnings"][:40], "qc": qc}
