"""Native MiniMax H3 via h3.c: explicit FL2VA anchors or ordered Ref2VA inputs.

The contract follows antirez/h3.c 8974cc0. Validation reads directory/index metadata only; it never maps weights.
Every actual submission has a fresh, fail-closed memory check. No service or resident model is stopped here.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from storyagent.domain import MediaKind
from storyagent.domain.errors import ErrorCode, WaitReason

from ..broker import required_free_gib, system_available_gib
from ..contracts import (
    AdapterError,
    ArtifactSpec,
    Capabilities,
    JobContext,
    JobRecord,
    ResourceDeferred,
    ValidationIssue,
)
from ..probe import find_tool
from ._subprocess import Command, SubprocessAdapter

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
AUDIO_EXT = {".wav", ".mp3", ".m4a", ".flac", ".ogg"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm"}
FPS, MAX_FRAMES, MAX_PIXELS = 24, 362, 768 * 1344
SCHEMA: dict[str, dict[str, Any]] = {
    **{k: {"type": "int", "min": 32, "max": 4096}
       for k in ("width", "height", "render_width", "render_height")},
    "fps": {"type": "int", "choices": [FPS]},
    "frames": {"type": "int", "min": 5, "max": MAX_FRAMES},
    "seconds": {"type": "float", "min": 5 / FPS, "max": MAX_FRAMES / FPS},
    "steps": {"type": "int", "min": 2, "max": 1000},
    "reuse": {"type": "int", "choices": [1, 2, 3]},
    "layers": {"type": "int", "min": 35, "max": 50},
    "core_reuse": {"type": "int", "min": 1, "max": 6},
    **{k: {"type": "bool"} for k in ("token_reduction", "ssd_streaming", "snap_frames", "int8_row_fc2", "profile")},
    "ref_image_size": {"type": "str", "choices": ["match", "max"]},
    "mode": {"type": "str", "choices": ["auto", "t2v", "i2v", "fl2va", "ref2va"]},
}
_PHASE = re.compile(r"(?:^|[\r\n])([A-Za-z][A-Za-z0-9 -]*?)\s+(\d+)\s*/\s*(\d+)")
_STEP = re.compile(r"(?:step|pass|denois\w*)\D{0,40}(\d+)\s*/\s*(\d+)", re.I)


def snap_frames(frames: int) -> int:
    """Native h3_align_frame_count rounds UP to 5 + 17n, never to the nearest count."""
    return 5 + max(0, math.ceil((frames - 5) / 17)) * 17


def requested_frames(params: Any) -> int:
    return math.floor(float(params["seconds"]) * FPS + 0.5) if "seconds" in params else int(params.get("frames", 56))


def missing_weights(root: Path | None, *, references: bool = False) -> list[str]:
    """File/index inventory only, shared by health and per-job validation; no tensor reads or auto-downloads."""
    if root is None:
        return ["MiniMax-H3 directory"]
    missing = []
    for variant in (("FL2VA", "Ref2VA") if references else ("FL2VA",)):
        for name in ("transformer/config.json", "tokenizer/tokenizer.json"):
            if not (root / variant / name).is_file():
                missing.append(f"{variant}/{name}")
        for component in ("transformer", "text_encoder", "video_vae/source", "audio_vae"):
            folder = root / variant / component
            index = folder / "model.safetensors.index.json"
            if index.is_file():
                try:
                    names = set(json.loads(index.read_text())["weight_map"].values())
                    if not names or any(not isinstance(n, str) or Path(n).is_absolute() or ".." in Path(n).parts
                                        for n in names):
                        raise ValueError("invalid shard map")
                    files = [folder / n for n in names]
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    missing.append(str(index.relative_to(root)))
                    continue
            else:
                files = list(folder.glob("*.safetensors"))
            if not files:
                missing.append(f"{variant}/{component}/*.safetensors")
            for path in files:
                if not path.is_file() or path.stat().st_size == 0:
                    missing.append(str(path.relative_to(root)))
    return missing


def _abs(raw: Any, ctx: JobContext) -> Path:
    path = Path(str(raw)).expanduser()
    return (path if path.is_absolute() else ctx.settings.home / path).resolve()


@dataclass
class References:
    mode: str = "auto"
    first: list[Path] = field(default_factory=list)
    last: list[Path] = field(default_factory=list)
    ordered: list[tuple[str, Path, Path | None]] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)

    def files(self) -> list[Path]:
        return [*self.first, *self.last, *[p for _, p, _ in self.ordered],
                *[p for _, _, p in self.ordered if p is not None]]


def classify(job: JobRecord, ctx: JobContext) -> References:
    """Preserve explicit roles and interleaved reference order; never turn a dict into a filename."""
    mode = str(job.inputs.get("mode") or job.params.get("mode") or "auto")
    out = References(mode)
    raw = list(job.inputs.get("refs") or [])

    def general_reference(ref: Any) -> bool:
        role = str(ref.get("role", "")) if isinstance(ref, dict) else ""
        value = ref.get("path") if isinstance(ref, dict) else ref
        return role.startswith(("ref_", "reference_", "silent_", "video_audio")) or (
            isinstance(value, str) and Path(value).suffix.lower() in AUDIO_EXT | VIDEO_EXT)

    general = mode == "ref2va" or (mode == "auto" and any(general_reference(r) for r in raw))
    for ref in raw:
        role = str(ref.get("role", "")) if isinstance(ref, dict) else ""
        value = ref.get("path") if isinstance(ref, dict) else ref
        if not isinstance(value, str) or not value:
            out.issues.append("every reference requires a file path")
            continue
        path = _abs(value, ctx)
        suffix = path.suffix.lower()
        if role in {"first_frame", "start_image"}:
            out.first.append(path)
        elif role in {"last_frame", "end_image"}:
            out.last.append(path)
        elif suffix in IMAGE_EXT and role in {"", "image", "ref_image", "reference_image"}:
            if general or role in {"ref_image", "reference_image"}:
                out.ordered.append(("--ref-image", path, None))
            else:
                (out.first if not out.first else out.last).append(path)
        elif suffix in AUDIO_EXT and role in {"", "audio", "ref_audio", "reference_audio"}:
            out.ordered.append(("--ref-audio", path, None))
        elif suffix in VIDEO_EXT and role in {
                "", "video", "ref_video", "reference_video", "silent_video", "video_audio"}:
            audio = ref.get("audio") if isinstance(ref, dict) else None
            if role == "video_audio" and not audio:
                out.issues.append("video_audio requires its separate audio path")
            flag = "--ref-silent-video" if role == "silent_video" else (
                "--ref-video-audio" if role == "video_audio" else "--ref-video")
            out.ordered.append((flag, path, _abs(audio, ctx) if audio else None))
        else:
            out.issues.append(f"unsupported reference role or file type: {role or suffix}")
    for key, target in (("first_frame", out.first), ("last_frame", out.last)):
        if job.inputs.get(key):
            path = _abs(job.inputs[key], ctx)
            if path not in target:
                target.append(path)
    return out


class H3Adapter(SubprocessAdapter):
    provider = "h3"

    def __init__(self, poll_interval_sec: float = 3.0) -> None:
        super().__init__()
        self.poll_interval_sec = poll_interval_sec

    def capabilities(self) -> Capabilities:
        return Capabilities(kinds=(MediaKind.VIDEO_AV, MediaKind.VIDEO_GENERATE), heavy=True, supports_cancel=True,
                            supports_reattach=False, param_schema=SCHEMA, poll_interval_sec=self.poll_interval_sec)

    @staticmethod
    def _paths(ctx: JobContext) -> tuple[Path | None, Path | None]:
        def absolute(path: Path | None) -> Path | None:
            return _abs(path, ctx) if path is not None else None
        return absolute(ctx.settings.tool_path("h3", "binary")), absolute(ctx.settings.tool_path("h3", "model_dir"))

    def validate(self, job: JobRecord, ctx: JobContext) -> list[ValidationIssue]:
        binary, model_dir = self._paths(ctx)
        if binary is None or not binary.is_file() or not os.access(binary, os.X_OK):
            return [ValidationIssue(ErrorCode.MISSING_TOOL, "h3 binary not found", {"tool": str(binary)})]
        roles = classify(job, ctx)
        missing = missing_weights(model_dir, references=bool(roles.ordered))
        if missing:
            return [ValidationIssue(ErrorCode.MISSING_MODEL, "H3 weights incomplete", {"model": ", ".join(missing)})]
        if find_tool(ctx.settings, "ffmpeg") is None:
            return [ValidationIssue(ErrorCode.MISSING_TOOL, "h3 needs ffmpeg on PATH", {"tool": "ffmpeg"})]
        issues: list[ValidationIssue] = []

        def bad(msg: str, code: ErrorCode = ErrorCode.INVALID_INPUT) -> None:
            issues.append(ValidationIssue(code, msg, {"detail": msg}))

        if not str(job.inputs.get("prompt", "")).strip():
            bad("a prompt is required")
        if roles.mode not in {"auto", "t2v", "i2v", "fl2va", "ref2va"}:
            bad("unsupported H3 mode; audio-driven lip sync must use its explicit lipsync backend")
        if roles.mode == "ref2va" and not roles.ordered:
            bad("ref2va requires ordered references")
        if roles.mode == "fl2va" and roles.ordered:
            bad("fl2va cannot carry ordered Ref2VA references")
        for path in [*roles.first, *roles.last]:
            if path.suffix.lower() not in IMAGE_EXT:
                bad("first/last frame anchors must be images")
        for msg in roles.issues:
            bad(msg)
        for path in roles.files():
            if not path.is_file():
                bad(f"reference file not found: {path}")
        if len(roles.first) > 1 or len(roles.last) > 1:
            bad("FL2VA accepts only one first and one last frame; use ref2va for ordered reference images")
        if (roles.first or roles.last) and roles.ordered:
            bad("first/last frame anchors and Ref2VA references cannot be combined")
        if roles.last and not roles.first:
            bad("a last frame needs a first frame")
        if roles.mode == "t2v" and roles.files():
            bad("t2v cannot carry frame anchors or references")
        if roles.mode == "i2v" and not roles.first:
            bad("i2v requires a first-frame image")
        images = sum(flag == "--ref-image" for flag, _, _ in roles.ordered)
        videos = sum(flag in {"--ref-video", "--ref-silent-video", "--ref-video-audio"} for flag, _, _ in roles.ordered)
        audio = sum(flag in {"--ref-audio", "--ref-video", "--ref-video-audio"} for flag, _, _ in roles.ordered)
        if len(roles.ordered) > 12 or images > 9 or videos > 3 or audio > 3:
            bad("Ref2VA limits: 12 references total, 9 images, 3 videos and 3 audio inputs")
        if roles.ordered and not (images or videos):
            bad("Ref2VA audio needs an image or video reference; it is not standalone speech generation")
        if "frames" in job.params and "seconds" in job.params:
            bad("give frames or seconds, not both")
        try:
            p = job.params
            width, height = int(p.get("width", 864)), int(p.get("height", 480))
            if min(width, height) < 32 or width % 32 or height % 32 or width * height > MAX_PIXELS:
                bad("H3 canvas must use multiples of 32 and no more than 768*1344 pixels", ErrorCode.INVALID_PARAMS)
            rw, rh = int(p.get("render_width", 0)), int(p.get("render_height", 0))
            if (rw or rh) and (not rw or not rh or min(rw, rh) < 32 or rw % 32 or rh % 32 or rw > width
                               or rh > height or rw * height != rh * width):
                bad("render canvas must be same-aspect multiples of 32, no larger than output",
                    ErrorCode.INVALID_PARAMS)
            frames = snap_frames(requested_frames(p))
            if frames > MAX_FRAMES or (roles.ordered and frames < 22):
                bad("H3 aligned frames must be <=362, and >=22 for Ref2VA", ErrorCode.INVALID_PARAMS)
            if p.get("ssd_streaming") and p.get("int8_row_fc2"):
                bad("SSD streaming and int8 row FC2 cannot be combined", ErrorCode.INVALID_PARAMS)
            if int(p.get("reuse", 1)) > 1 and int(p.get("core_reuse", 1)) > 1:
                bad("core reuse and denoiser reuse cannot be combined", ErrorCode.INVALID_PARAMS)
        except (TypeError, ValueError, OverflowError):
            bad("invalid numeric H3 parameter", ErrorCode.INVALID_PARAMS)
        return issues

    def submit(self, job: JobRecord, ctx: JobContext) -> str:
        available, required = system_available_gib(), required_free_gib(job, ctx.settings)
        ctx.log("resource_guard", available_gib=available, required_gib=required)
        if available is None or available < required:
            raise ResourceDeferred(WaitReason.SYSTEM_MEMORY, available_gib=available, required_gib=required)
        for name in ("negative_prompt", "text"):
            if job.inputs.get(name):
                ctx.log("unsupported_input", "warning", field=name, engine="h3.c")
        return super().submit(job, ctx)

    def command(self, job: JobRecord, ctx: JobContext) -> Command:
        binary, model_dir = self._paths(ctx)
        assert binary is not None and model_dir is not None
        p = job.params
        argv = [str(binary), "-d", str(model_dir), "-p", str(job.inputs["prompt"]), "-o", str(ctx.work_dir / "h3.mp4")]
        for key in ("width", "height", "render_width", "render_height", "steps", "reuse", "layers", "core_reuse"):
            if key in p:
                argv += ["--" + key.replace("_", "-"), str(p[key])]
        if "seconds" in p:
            argv += ["--seconds", str(p["seconds"])]
        elif "frames" in p:
            frames = int(p["frames"])
            argv += ["--frames", str(snap_frames(frames) if p.get("snap_frames", True) else frames)]
        if job.seed is not None:
            argv += ["--seed", str(job.seed)]
        if "ref_image_size" in p:
            argv += ["--ref-image-size", str(p["ref_image_size"])]
        for key, flag in (("token_reduction", "--token-reduction"), ("ssd_streaming", "--ssd-streaming"),
                          ("int8_row_fc2", "--use-int8-row-fc2"), ("profile", "--profile")):
            if p.get(key, key == "profile"):
                argv.append(flag)
        roles = classify(job, ctx)
        for paths, flag in ((roles.first, "--first-frame"), (roles.last, "--last-frame")):
            for path in paths:
                argv += [flag, str(path)]
        for flag, path, audio in roles.ordered:
            argv += [flag, str(path)]
            if audio is not None:
                argv.append(str(audio))
        ffmpeg = find_tool(ctx.settings, "ffmpeg")
        env = {"PATH": f"{ffmpeg.parent}{os.pathsep}{os.environ.get('PATH', '')}"} if ffmpeg else {}
        return Command(argv, cwd=binary.parent, env=env)

    def progress(self, job: JobRecord, log_text: str) -> tuple[float, str]:
        phases = _PHASE.findall(log_text)
        if phases:
            phase, done, total = phases[-1]
            value = int(done) / max(int(total), 1)
            phase = phase.strip().lower()
            for name, key, start, weight in (
                ("ffmpeg", "mux", 0.98, 0.01), ("vae encoder", "reference", 0.02, 0.05),
                ("video vae", "video", 0.90, 0.07),
                ("audio vae", "audio", 0.86, 0.03), ("denois", "denoise", 0.15, 0.70),
                ("dit", "dit", 0.09, 0.05), ("text encoder", "text", 0.02, 0.06),
                ("qwen vision", "reference", 0.02, 0.04), ("tokenizer", "text", 0.01, 0.01),
            ):
                if name in phase:
                    return min(start + weight * value, 0.99), f"adapter.h3.progress.{key}|{done}/{total}"
        hits = _STEP.findall(log_text)
        if hits:
            done, total = map(int, hits[-1])
            return min(0.15 + 0.7 * done / max(total, 1), 0.85), f"adapter.h3.progress.denoise|{done}/{total}"
        return 0.01, "adapter.h3.progress.loading"

    def collect(self, job: JobRecord, ctx: JobContext) -> list[ArtifactSpec]:
        out = ctx.work_dir / "h3.mp4"
        if not out.is_file() or out.stat().st_size == 0:
            raise AdapterError(ErrorCode.OUTPUT_MISSING, "h3 finished but wrote no video")
        model = ctx.settings.models[job.model_ref]
        binary, _ = self._paths(ctx)
        # Profile lines contain timings/counters, not prompts or full paths. Persist them before scratch cleanup.
        text = self.log_path(ctx).read_text(errors="replace")
        profiles = [line.strip() for line in text.splitlines() if line.startswith("h3 profile:")][-50:]
        meta = {"engine": "h3.c", "seed": job.seed, "attribution": model.attribution, "license_tag": model.license_tag,
                "requested_frames": requested_frames(job.params),
                "aligned_frames": snap_frames(requested_frames(job.params)),
                "fps": FPS, "variant": "Ref2VA" if classify(job, ctx).ordered else "FL2VA", "native_profile": profiles,
                "binary_sha256": hashlib.sha256(binary.read_bytes()).hexdigest() if binary else None}
        return [ArtifactSpec(out, metadata=meta)]
