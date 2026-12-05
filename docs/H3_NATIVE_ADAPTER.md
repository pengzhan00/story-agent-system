# H3 native adapter contract and validation

Updated: 2026-12-05. Native reference: `antirez/h3.c` commit `8974cc0`.

## Decision

Keep the current video defaults and quality tiers. Native MiniMax H3 is an optional backend until a comparable,
quality-reviewed benchmark establishes its place. M5 Max / 128 GiB hardware, installed weights and upstream kernel
benchmarks do not establish the fastest end-to-end production route.

Upstream: https://github.com/antirez/h3.c . Its approximately 3.5 s result is **four-pass denoising at 512×512×22**,
not time from job submission to a ready MP4. Existing local H3 and LTX job histories use different durations,
resolutions and quality settings; their averages are not a fair comparison. The adapter remains a cancellable
one-process-per-job runner. It does not implement the upstream interactive session cache or an absent `h3batch`.

## Modes and references

| Request | Native route | Contract |
| --- | --- | --- |
| Prompt only / `mode=t2v` | FL2VA | No frame anchors or references |
| `mode=i2v` | FL2VA | One first frame, optional last frame |
| `mode=fl2va` | FL2VA | Prompt only or first/last anchors |
| `mode=ref2va` | Ref2VA | Ordered image, video and audio references; no first/last anchors |
| `mode=auto` (existing requests) | Inferred | One/two plain images become anchors; audio/video or explicit reference roles select Ref2VA |

Structured references retain roles and order. `asset:` values are resolved by the common gate before classification.
Three or more untyped images are rejected instead of silently replacing the last frame: explicitly choose Ref2VA.

```json
{
  "mode": "i2v",
  "prompt": "A fixed shot of the same woman turning toward the window.",
  "refs": [
    {"role": "first_frame", "path": "asset:<first-image-id>"},
    {"role": "last_frame", "path": "asset:<last-image-id>"}
  ]
}
```

For Ref2VA, use `ref_image`, `ref_audio`, `ref_video`, `silent_video`, or
`{"role":"video_audio","path":"asset:<video-id>","audio":"asset:<audio-id>"}`.
Limits: 12 references, 9 images, 3 videos, 3 audio slots. Ordinary video reserves an embedded-audio slot; use
`silent_video` to deliberately omit it. Audio must accompany a visual reference. These are native reference inputs,
not an assertion of speech/lyric lip-sync accuracy. Route explicit a2v lip sync to its dedicated backend.

`negative_prompt` and `text` are not independent h3.c CLI inputs. Non-empty values generate an `unsupported_input`
warning; they are not silently advertised as consumed. Desired visible action belongs in the prompt. Do not assume
that a dialogue text field makes H3 speak the exact line or synchronizes Chinese lips.

## Native parameter invariants

- Width/height: at least 32, multiples of 32, at most 768×1344 total pixels. Native 1080p needs a later upscale.
- Render width/height: both set together, multiples of 32, exact same aspect ratio, no larger than output.
- Fixed 24 fps. Supply **frames or seconds**. Frame count rounds upward to `5+17n`, at most 362; Ref2VA needs at
  least 22 aligned frames. Example: request 60 → 73 frames, not 56. `snap_frames=false` delegates the same upward
  alignment to native H3. Measured output duration comes from ffprobe, not predicted metadata.
- Steps 2–1000, layers 35–50, reuse 1–3, core reuse 1–6. Denoiser reuse >1 and core reuse >1 cannot combine.
- SSD streaming and int8 row FC2 cannot combine. Streaming is a memory/speed tradeoff, not a speed preset.
- Invalid native combinations are refused by the common preflight/worker gate before the binary starts.

The shared health/job inventory reads only directory entries, JSON shard maps, existence and file sizes. FL2VA
bootstrap components are mandatory; ordered requests additionally check Ref2VA components. A root `model_index.json`
alone proves nothing. Missing shards fail before process launch. This is an inventory, not tensor integrity validation.

## Memory and recovery

The H3 floor is **88 GiB + runtime memory headroom** (default 8 GiB → 96 GiB required available). This is a
conservative scheduling policy, **not a measured peak or a guarantee against OS pressure**. Legacy 48 GiB model
entries cannot weaken it; larger declared requirements are respected. SSD streaming does not bypass it.

1. The scheduler reads whole-machine available memory, checks other managed GPU work and observed external
   Phosphene/Comfy queues. The H3 check remains active even if the generic memory check is disabled.
2. Immediately before spawning H3, the adapter samples memory again. Unknown or insufficient memory raises
   `ResourceDeferred`: no process is started, the job returns to queued, and no retry attempt is spent.
3. A `submission_deferred` event distinguishes this safe wait from uncertain graph submissions. A graph can resume
   it without duplicate external work or a false reconciliation failure.

No other app is exited; the existing LLM unload policy is unchanged. Idle/resident apps are not automatically
unloaded. Memory probes observe OS estimates and external queues, not every possible unmanaged GPU process.

## Evidence retained

`--profile` is on by default (opt out with `profile=false`). Artifacts keep native profile lines, binary SHA-256,
seed, variant, requested/aligned frame counts, attribution and licence. Profile lines survive scratch cleanup.
Worker ffprobe remains authoritative for actual file duration/dimensions. Phases have locale keys; queue, workshop
and candidate views use the shared progress formatter.

## Verification boundary

2026-12-05: local M5 Max / 128 GiB; native source and `h3 --help` inspected; FL2VA and Ref2VA inventories complete.
No actual H3/LTX inference, model loading, service startup, application quit, production restart or default engine
switch was performed. Stub CLI tests produce real tiny MP4s for the normal worker/ffprobe path. Resource-race tests
cover both standalone and graph-owned jobs. Removing the pre-spawn guard makes the resource-race regressions fail.

Focused checks: 119 passing backend tests (video adapter, broker, worker, health, control graph and locale); ruff; mypy; web typecheck,
lint, build and 9 passing workshop history/locale/format component tests. Browser plugin and installed Playwright were absent;
actual browser visual QA was not performed. Vite reports the existing >500 kB bundle advisory. Backend full suite,
full web suite, real model quality and performance tests remain outside this focused validation.

## Fair benchmark next step (not queued)

After explicit scheduling and sufficient memory:

1. Serialize engines, keep other heavy queues idle, and record resource snapshots and native binary/config hashes.
2. Compare t2v and i2v separately using the same prompt, seed, 512×512 output and **73 frames at 24 fps** (valid for
   both H3 and LTX). i2v must use the same start image. Match delivered audio requirements too.
3. Record queue wait separately from end-to-end process time, encoding/loading/denoising/decoding/muxing, actual
   frame count/duration and memory. Report first-run and repeated-process filesystem-cache effects separately;
   do not label a fresh process an interactive warm session.
4. Compare current quality tiers first. An additional proposed H3 20-step/45-layer/reuse-2/core-reuse-1 run is a
   separate speed/quality tradeoff, not an applied default. Step counts across model architectures are not equal
   quality. Inspect identity, clothes, action, temporal stability and audio before accepting a faster route.
5. Change the default only after comparable end-to-end evidence and human quality acceptance.

Engineering rule: external CLI capability changes must update schema, reference compiler, shared preflight,
resource admission, progress translation and provenance together. Never infer reference support from an extension
while discarding explicit roles; never use shortened frames as a silent performance optimization.
