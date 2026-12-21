"""Mask-guided local inpainting helpers: decode canvas PNG masks and blend edited regions with ffmpeg."""
from __future__ import annotations

import base64
import binascii
import io
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from storyagent.config import Settings
from storyagent.util import new_id

from .contracts import AdapterError, ErrorCode
from .probe import find_tool

if TYPE_CHECKING:
    from .ledger import Ledger

_PNG_HEADER = b"\x89PNG\r\n\x1a\n"
_MAX_MASK_BYTES = 16 * 1024 * 1024
_MAX_MASK_DIM = 8192


def save_mask_data_url(home: Path, asset_id: str, data_url: str) -> str:
    """Decode a ``data:image/png;base64,...`` mask and store it under ``work/masks/``; return relative path."""
    raw = data_url.strip()
    if "," in raw and raw.startswith("data:"):
        header, payload = raw.split(",", 1)
        if "image/png" not in header or ";base64" not in header:
            raise ValueError("mask must be a base64 PNG data URL")
    else:
        payload = raw
    if len(payload) > _MAX_MASK_BYTES * 2:
        raise ValueError("mask payload exceeds maximum allowed size")
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid base64 mask payload") from exc
    if len(data) > _MAX_MASK_BYTES:
        raise ValueError("mask image exceeds 16 MiB limit")
    if not data.startswith(_PNG_HEADER):
        raise ValueError("mask payload is not a valid PNG")
    try:
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(io.BytesIO(data)) as img:
            img.verify()
        with Image.open(io.BytesIO(data)) as img:
            w, h = img.size
            if img.format != "PNG" or w < 1 or h < 1 or w > _MAX_MASK_DIM or h > _MAX_MASK_DIM:
                raise ValueError("mask PNG dimensions out of range")
    except ImportError:
        if b"IEND" not in data[-16:]:
            raise ValueError("truncated PNG mask payload") from None
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("corrupt PNG mask payload") from exc
    rel = f"work/masks/{asset_id}_{new_id()[:8]}.png"
    target = home / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return rel


def resolve_inpaint_paths(
    settings: Settings,
    ledger: Ledger,
    *,
    project_id: int | None,
    source_asset_id: str,
    mask_rel: str,
) -> tuple[Path, Path]:
    """Re-resolve and authorize base asset and mask paths strictly within ``settings.home``."""
    home = settings.home.resolve()
    asset = ledger.get_asset(source_asset_id)
    if project_id is not None and asset.project_id != project_id:
        raise AdapterError(ErrorCode.OUTPUT_INVALID, "inpaint source asset does not belong to job project")
    if not asset.path or Path(asset.path).is_absolute():
        raise AdapterError(ErrorCode.OUTPUT_INVALID, "invalid inpaint source path")
    base = (home / asset.path).resolve()
    if not base.is_relative_to(home) or not base.is_file():
        raise AdapterError(ErrorCode.OUTPUT_MISSING, "inpaint source image missing")
    masks_root = (home / "work" / "masks").resolve()
    if not mask_rel or Path(mask_rel).is_absolute():
        raise AdapterError(ErrorCode.OUTPUT_INVALID, "invalid inpaint mask path")
    mask = (home / mask_rel).resolve()
    if not mask.is_relative_to(masks_root) or not mask.is_file():
        raise AdapterError(ErrorCode.OUTPUT_MISSING, "inpaint mask image missing")
    return base, mask


def composite_with_mask(
    settings: Settings, *, base: Path, overlay: Path, mask: Path, out: Path, feather_px: int = 12,
) -> None:
    """Blend ``overlay`` onto ``base`` using grayscale ``mask`` (white = keep edited, black = keep original)."""
    ffmpeg = find_tool(settings, "ffmpeg")
    if ffmpeg is None:
        raise AdapterError(ErrorCode.MISSING_TOOL, "ffmpeg not found for mask compositing", tool="ffmpeg")
    if not base.is_file() or not overlay.is_file() or not mask.is_file():
        raise AdapterError(ErrorCode.OUTPUT_MISSING, "missing base, overlay, or mask image for inpainting")
    tmp = out.with_name(f".inpaint_{new_id()[:8]}{out.suffix}")
    if feather_px <= 0:
        mask_filter = "[m]format=gray[mb];"
        scale_flags = "neighbor"
    else:
        sigma = max(1.0, float(feather_px) / 2.0)
        mask_filter = f"[m]format=gray,gblur=sigma={sigma:.1f}[mb];"
        scale_flags = "bilinear"
    flt = (
        f"[1:v][0:v]scale2ref[ov][bg];"
        f"[2:v][bg]scale2ref=flags={scale_flags}[m][bg2];"
        f"{mask_filter}"
        f"[ov]format=rgba[ov2];"
        f"[ov2][mb]alphamerge[fg];"
        f"[bg2]format=rgba[bg3];"
        f"[bg3][fg]overlay=0:0:format=auto[out]"
    )
    cmd = [
        str(ffmpeg), "-y", "-i", str(base), "-i", str(overlay), "-i", str(mask),
        "-filter_complex", flt, "-map", "[out]", "-frames:v", "1", str(tmp),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    except subprocess.TimeoutExpired as exc:
        tmp.unlink(missing_ok=True)
        raise AdapterError(ErrorCode.OUTPUT_INVALID, "mask composite timed out") from exc
    if res.returncode != 0 or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        raise AdapterError(ErrorCode.OUTPUT_INVALID, f"mask composite failed: {res.stderr[-240:]}")
    tmp.replace(out)
