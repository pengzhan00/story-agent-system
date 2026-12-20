"""Mask-guided local inpainting helpers: decode canvas PNG masks and blend edited regions with ffmpeg."""
from __future__ import annotations

import base64
import binascii
import subprocess
from pathlib import Path

from storyagent.config import Settings
from storyagent.util import new_id

from .contracts import AdapterError, ErrorCode
from .probe import find_tool

_PNG_HEADER = b"\x89PNG\r\n\x1a\n"


def save_mask_data_url(home: Path, asset_id: str, data_url: str) -> str:
    """Decode a ``data:image/png;base64,...`` mask and store it under ``work/masks/``; return relative path."""
    raw = data_url.strip()
    if "," in raw and raw.startswith("data:"):
        header, payload = raw.split(",", 1)
        if "image/png" not in header or ";base64" not in header:
            raise ValueError("mask must be a base64 PNG data URL")
    else:
        payload = raw
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid base64 mask payload") from exc
    if not data.startswith(_PNG_HEADER):
        raise ValueError("mask payload is not a valid PNG")
    rel = f"work/masks/{asset_id}_{new_id()[:8]}.png"
    target = home / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return rel


def composite_with_mask(
    settings: Settings, *, base: Path, overlay: Path, mask: Path, out: Path, feather_px: int = 12,
) -> None:
    """Blend ``overlay`` onto ``base`` using grayscale ``mask`` (white = keep edited, black = keep original)."""
    ffmpeg = find_tool(settings, "ffmpeg")
    if ffmpeg is None:
        raise AdapterError(ErrorCode.MISSING_TOOL, "ffmpeg not found for mask compositing", tool="ffmpeg")
    if not base.is_file() or not overlay.is_file() or not mask.is_file():
        raise AdapterError(ErrorCode.OUTPUT_MISSING, "missing base, overlay, or mask image for inpainting")
    sigma = max(1.0, float(feather_px) / 2.0)
    tmp = out.with_name(f".inpaint_{new_id()[:8]}{out.suffix}")
    flt = (
        f"[1:v][0:v]scale2ref[ov][bg];"
        f"[2:v][bg]scale2ref=flags=bilinear[m][bg2];"
        f"[m]format=gray,gblur=sigma={sigma:.1f}[mb];"
        f"[ov]format=rgba[ov2];"
        f"[ov2][mb]alphamerge[fg];"
        f"[bg2]format=rgba[bg3];"
        f"[bg3][fg]overlay=0:0:format=auto[out]"
    )
    cmd = [
        str(ffmpeg), "-y", "-i", str(base), "-i", str(overlay), "-i", str(mask),
        "-filter_complex", flt, "-map", "[out]", "-frames:v", "1", str(tmp),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        raise AdapterError(ErrorCode.OUTPUT_INVALID, f"mask composite failed: {res.stderr[-240:]}")
    tmp.replace(out)
