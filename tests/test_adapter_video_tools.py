"""h3 (video+audio) adapter against a stub executable."""
from __future__ import annotations

import json
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from storyagent.domain import JobStatus, MediaKind
from storyagent.domain.errors import ErrorCode
from storyagent.media.adapters.h3 import H3Adapter, snap_frames
from storyagent.media.probe import find_tool

from .adapter_kit import Rig, h3_weights, job, make_rig, make_settings

H3_STUB = textwrap.dedent(f'''\
    #!{sys.executable}
    import json, os, sys
    a = sys.argv[1:]
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "calls.jsonl"), "a", encoding="utf-8") as fh:
        rec = {{"argv": a, "path": os.environ.get("PATH", ""), "cwd": os.getcwd()}}
        fh.write(json.dumps(rec, ensure_ascii=False) + "\\n")
    prompt = a[a.index("-p") + 1]
    for i in range(1, 4):
        print(f"denoising step {{i}}/3", flush=True)
    print("h3 profile: total inference wall=1.2s peak=8GiB", flush=True)
    if prompt == "FAIL":
        print("h3: out of memory", flush=True)
        sys.exit(3)
    if prompt != "NOFILE":
        import shutil
        shutil.copy(os.path.join(here, "tiny.mp4"), a[a.index("-o") + 1])
''')


@pytest.fixture(autouse=True)
def simulated_free_memory(monkeypatch) -> None:
    monkeypatch.setattr("storyagent.media.worker.system_available_gib", lambda: 128.0)
    monkeypatch.setattr("storyagent.media.adapters.h3.system_available_gib", lambda: 128.0)


def tiny_mp4(dest: Path) -> None:
    """A real (1 s, 64x112) clip: the worker checks every output with ffprobe."""
    tool = find_tool(make_settings(dest.parent / "probe-home"), "ffmpeg")
    if tool is None:
        pytest.skip("ffmpeg not installed")
    subprocess.run([str(tool), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=64x112:rate=8:duration=1",
                    "-pix_fmt", "yuv420p", str(dest)], check=True)


def stub_ffmpeg(tmp_path: Path) -> Path:
    f = tmp_path / "bin" / "ffmpeg"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("#!/bin/sh\nexit 0\n")
    f.chmod(f.stat().st_mode | stat.S_IXUSR)
    return f


def build_h3(tmp_path: Path, *, binary: bool = True, weights: bool = True) -> Rig:
    root = tmp_path / "h3tool"
    root.mkdir(parents=True, exist_ok=True)
    if binary:
        (root / "h3").write_text(H3_STUB)
        (root / "h3").chmod(0o755)
        tiny_mp4(root / "tiny.mp4")
    model = tmp_path / "minimax"
    if weights:
        h3_weights(model)
    ff = stub_ffmpeg(tmp_path)
    services = f'[tools.h3]\nbinary = "{root / "h3"}"\nmodel_dir = "{model}"\n[tools.ffmpeg]\nbinary = "{ff}"\n'
    models = """
[models."h3-test"]
kind = "video.av"
provider = "h3"
license_tag = "minimax-h3-community"
commercial_ok = true
attribution = "MiniMax H3"
timeout_sec = 30
"""
    return make_rig(make_settings(tmp_path, services=services, models=models), H3Adapter(poll_interval_sec=0.02))


def h3_calls(tmp_path: Path) -> list[dict]:
    f = tmp_path / "h3tool" / "calls.jsonl"
    return [json.loads(x) for x in f.read_text("utf-8").splitlines()] if f.exists() else []


def flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


def test_h3_frames_snap_to_5_plus_17n() -> None:
    assert [snap_frames(x) for x in (1, 22, 56, 57, 70, 120)] == [5, 22, 56, 73, 73, 124]


def test_h3_generates_with_a_first_frame_and_carries_the_attribution(tmp_path: Path) -> None:
    rig = build_h3(tmp_path)
    frame = tmp_path / "first.png"
    frame.write_bytes(b"png")
    rec, [a] = rig.run(job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "a knight rides", "refs": [str(frame)]}, seed=9,
                           params={"width": 480, "height": 864, "frames": 60, "steps": 12, "layers": 40, "reuse": 3}))
    assert rec.status is JobStatus.COMPLETED, (rec.error_code, rec.error_message)
    [call] = h3_calls(tmp_path)
    argv = call["argv"]
    assert flag(argv, "-d") == str(tmp_path / "minimax") and flag(argv, "-p") == "a knight rides"
    assert (flag(argv, "--width"), flag(argv, "--height"), flag(argv, "--frames")) == ("480", "864", "73")
    assert (flag(argv, "--steps"), flag(argv, "--layers"), flag(argv, "--reuse"), flag(argv, "--seed")) == (
        "12", "40", "3", "9")
    assert flag(argv, "--first-frame") == str(frame) and "--ref-image" not in argv
    assert call["path"].startswith(str(tmp_path / "bin"))                  # h3 shells out to ffmpeg
    assert Path(call["cwd"]).resolve() == (tmp_path / "h3tool").resolve()     # it finds its Metal shader there
    assert a.metadata["attribution"] == "MiniMax H3" and a.metadata["engine"] == "h3.c"
    assert a.metadata["requested_frames"] == 60 and a.metadata["aligned_frames"] == 73
    assert a.metadata["native_profile"] == ["h3 profile: total inference wall=1.2s peak=8GiB"]
    assert len(a.metadata["binary_sha256"]) == 64 and "--profile" in argv


def test_h3_passes_the_m5_and_reference_size_switches(tmp_path: Path) -> None:
    rig = build_h3(tmp_path)
    rec, _ = rig.run(job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "x"}, seed=1,
                         params={"int8_row_fc2": True, "ref_image_size": "max", "token_reduction": False}))
    assert rec.status is JobStatus.COMPLETED, (rec.error_code, rec.error_message)
    [call] = h3_calls(tmp_path)
    assert "--use-int8-row-fc2" in call["argv"] and flag(call["argv"], "--ref-image-size") == "max"
    assert "--token-reduction" not in call["argv"]


def test_h3_roles_of_reference_files(tmp_path: Path) -> None:
    rig = build_h3(tmp_path)
    img1, img2, wav = tmp_path / "a.png", tmp_path / "b.png", tmp_path / "v.wav"
    for f in (img1, img2, wav):
        f.write_bytes(b"x")
    rig.run(job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "p", "refs": [str(img1), str(img2), str(wav)]}, seed=1))
    argv = h3_calls(tmp_path)[0]["argv"]
    assert flag(argv, "--ref-image") == str(img1) and argv.count("--ref-image") == 2
    assert flag(argv, "--ref-audio") == str(wav)
    rig.run(job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "q", "mode": "ref2va", "refs": [str(img1), str(img2)]},
                seed=2))
    argv2 = h3_calls(tmp_path)[1]["argv"]
    assert argv2.count("--ref-image") == 2 and "--first-frame" not in argv2


def test_h3_validation_and_failures(tmp_path: Path) -> None:
    rig = build_h3(tmp_path)
    img = tmp_path / "i.png"
    img.write_bytes(b"x")
    cases = [
        (job(MediaKind.VIDEO_AV, "h3-test", {"prompt": " "}), ErrorCode.INVALID_INPUT),
        (job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "p", "refs": [str(tmp_path / "no.png")]}),
         ErrorCode.INVALID_INPUT),
        (job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "p", "last_frame": str(img)}), ErrorCode.INVALID_INPUT),
        (job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "p"}, params={"frames": 22, "seconds": 2}),
         ErrorCode.INVALID_INPUT),
        (job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "p"}, params={"layers": 34}), ErrorCode.INVALID_PARAMS),
    ]
    for n, (j, code) in enumerate(cases):
        rec, _ = rig.run(job(j.kind, j.model_ref, dict(j.inputs), params=dict(j.params), seed=n))
        assert rec.error_code == code.value, (n, rec.error_message)
    assert not h3_calls(tmp_path)
    rec, assets = rig.run(job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "FAIL"}, seed=50))
    assert rec.status is JobStatus.WORKFLOW_ERROR and "out of memory" in (rec.error_message or "") and not assets
    rec2, _ = rig.run(job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "NOFILE"}, seed=51))
    assert rec2.error_code == ErrorCode.OUTPUT_MISSING.value


def test_h3_missing_tool_and_weights(tmp_path: Path) -> None:
    rec, _ = build_h3(tmp_path / "a", binary=False).run(job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "p"}))
    assert rec.error_code == ErrorCode.MISSING_TOOL.value
    rec2, _ = build_h3(tmp_path / "b", weights=False).run(job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "p"}))
    assert rec2.error_code == ErrorCode.MISSING_MODEL.value


def test_h3_progress_and_capabilities() -> None:
    a = H3Adapter()
    assert a.progress(None, "")[1] == "adapter.h3.progress.loading"                      # type: ignore[arg-type]
    frac, msg = a.progress(None, "denoising step 2/4\n")                  # type: ignore[arg-type]
    assert msg == "adapter.h3.progress.denoise|2/4" and abs(frac - 0.5) < 0.01
    # the real log: loading stages first (still "loading"), then "denoise enqueue" with padding before the count
    loading = "load transformer core       50/50  \rdenoise enqueue              0/40  Failed to import MPS module\r"
    assert a.progress(None, "load transformer core       12/50  ")[1] == "adapter.h3.progress.loading"   # type: ignore[arg-type]
    assert a.progress(None, loading + "denoise enqueue             10/40  ")[1] == "adapter.h3.progress.denoise|10/40"   # type: ignore[arg-type]
    caps = a.capabilities()
    assert caps.heavy and MediaKind.VIDEO_AV in caps.kinds



def test_h3_imported_duration_is_identical_in_preflight_draft_and_worker_command(tmp_path: Path) -> None:
    from dataclasses import replace

    rig = build_h3(tmp_path)
    model = replace(rig.settings.model("h3-test"), params={"frames": 56})
    # Keep the rig's settings object shared by its ledger and worker, as the production fixture does.
    rig.settings.models[model.ref] = model
    request = job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "A fixed camera on the sea"},
                  params={"seconds": 6, "frames": 145})
    drafted = rig.ledger.draft(request)
    assert drafted.params == {"seconds": 6}
    rec, _ = rig.run(request)
    assert rec.status is JobStatus.COMPLETED, (rec.error_code, rec.error_message)
    assert rec.params == drafted.params
    argv = h3_calls(tmp_path)[0]["argv"]
    assert flag(argv, "--seconds") == "6" and "--frames" not in argv
    failed, _ = rig.run(job(MediaKind.VIDEO_AV, "h3-test", {"prompt": "Another fixed shot"}, seed=42,
                            params={"seconds": 6, "frames": 56}))
    assert failed.status is JobStatus.FAILED_VALIDATION
    assert "give frames or seconds" in (failed.error_message or "")


@pytest.mark.parametrize('params', [
    {'width': 1024, 'height': 1024},
    {'width': 500},
    {'render_width': 512},
    {'width': 1024, 'height': 576, 'render_width': 512, 'render_height': 320},
    {'frames': 363},
    {'fps': 30},
    {'reuse': 2, 'core_reuse': 2},
    {'ssd_streaming': True, 'int8_row_fc2': True},
])
def test_h3_rejects_native_parameter_conflicts_before_start(tmp_path, params):
    rig = build_h3(tmp_path)
    try:
        rec, assets = rig.run(job(MediaKind.VIDEO_AV, 'h3-test', {'prompt': 'a lake'}, params=params))
        assert rec.status is JobStatus.FAILED_VALIDATION
        assert not assets and not h3_calls(tmp_path)
    finally:
        rig.worker.shutdown()


def test_h3_structured_anchors_and_interleaved_references_reach_native_flags(tmp_path):
    rig = build_h3(tmp_path)
    paths = [tmp_path / name for name in ('first.png', 'end.png', 'voice.wav', 'silent.mp4')]
    first, end, voice, video = paths
    for path in paths:
        path.write_bytes(b'stub')
    try:
        rec, _ = rig.run(job(MediaKind.VIDEO_AV, 'h3-test', {'prompt': 'a lake', 'refs': [
            {'role': 'first_frame', 'path': str(first)}, {'role': 'last_frame', 'path': str(end)}]}))
        assert rec.status is JobStatus.COMPLETED
        argv = h3_calls(tmp_path)[0]['argv']
        assert flag(argv, '--first-frame') == str(first) and flag(argv, '--last-frame') == str(end)
        rec, _ = rig.run(job(MediaKind.VIDEO_AV, 'h3-test', {'prompt': 'a lake', 'refs': [
            {'role': 'image', 'path': str(first)}, {'role': 'audio', 'path': str(voice)},
            {'role': 'silent_video', 'path': str(video)}, {'role': 'ref_image', 'path': str(end)}]}, seed=2))
        assert rec.status is JobStatus.COMPLETED
        argv = h3_calls(tmp_path)[1]['argv']
        start = argv.index('--ref-image')
        assert argv[start:] == ['--ref-image', str(first), '--ref-audio', str(voice),
                                '--ref-silent-video', str(video), '--ref-image', str(end)]
    finally:
        rig.worker.shutdown()


@pytest.mark.parametrize('mode,refs', [
    ('auto', [('first_frame', 'a.png'), ('ref_image', 'b.png')]),
    ('auto', [('', 'a.png'), ('', 'b.png'), ('', 'c.png')]),
    ('ref2va', [('ref_audio', 'a.wav')]),
    ('ref2va', [('ref_image', 'a.png')] * 10),
    ('ref2va', [('ref_image', 'a.png'), ('ref_audio', 'a.wav')] * 4),
    ('t2v', [('first_frame', 'a.png')]),
    ('a2v', [('ref_image', 'a.png'), ('ref_audio', 'a.wav')]),
])
def test_h3_does_not_silently_drop_or_reinterpret_invalid_references(tmp_path, mode, refs):
    rig = build_h3(tmp_path)
    structured = []
    for role, name in refs:
        path = tmp_path / name
        path.write_bytes(b'stub')
        structured.append({'role': role, 'path': str(path)})
    try:
        rec, _ = rig.run(job(MediaKind.VIDEO_AV, 'h3-test', {'prompt': 'a lake', 'mode': mode,
                                                          'refs': structured}))
        assert rec.status is JobStatus.FAILED_VALIDATION
        assert not h3_calls(tmp_path)
    finally:
        rig.worker.shutdown()


def test_h3_missing_reference_weights_fail_before_start(tmp_path):
    rig = build_h3(tmp_path)
    frame = tmp_path / 'first.png'
    frame.write_bytes(b'stub')
    (tmp_path / 'minimax/Ref2VA/transformer/model.safetensors').unlink()
    try:
        rec, _ = rig.run(job(MediaKind.VIDEO_AV, 'h3-test', {'prompt': 'a lake', 'mode': 'ref2va',
                                                          'refs': [str(frame)]}))
        assert rec.error_code == ErrorCode.MISSING_MODEL.value
        assert 'Ref2VA/transformer/model.safetensors' in rec.error_params['model']
        assert not h3_calls(tmp_path)
    finally:
        rig.worker.shutdown()


@pytest.mark.parametrize('available', [None, 95.0])
@pytest.mark.parametrize('graph_owned', [False, True])
def test_h3_memory_race_defers_without_starting_or_spending_attempt_then_resumes(tmp_path, monkeypatch,
                                                                              available, graph_owned):
    from storyagent.control.graph import GraphStore

    rig = build_h3(tmp_path)
    monkeypatch.setattr('storyagent.media.adapters.h3.system_available_gib', lambda: available)
    try:
        graph = GraphStore(rig.settings, rig.db, rig.ledger)
        if graph_owned:
            run = graph.submit({'nodes': [{'id': 'clip', 'kind': 'video.av', 'model_ref': 'h3-test',
                                          'inputs': {'prompt': 'a lake'}}]}, 'test')
            graph.tick()
            rec = rig.ledger.get_job(graph.get(run['id'])['nodes'][0]['job_id'])
        else:
            rec = rig.submit(job(MediaKind.VIDEO_AV, 'h3-test', {'prompt': 'a lake'}))
        claimed = rig.ledger.claim(rec.id, rig.worker.owner, 5)
        assert claimed is not None
        rig.worker._run(claimed)
        waiting = rig.ledger.get_job(rec.id)
        assert waiting.status is JobStatus.QUEUED and waiting.attempt == 0
        assert waiting.progress_msg == 'wait.system_memory' and waiting.external_id is None
        assert not h3_calls(tmp_path)
        assert 'submission_deferred' in [e['event'] for e in rig.ledger.events(rec.id)]
        monkeypatch.setattr('storyagent.media.adapters.h3.system_available_gib', lambda: 128.0)
        assert rig.worker.drain(5)
        assert rig.ledger.get_job(rec.id).status is JobStatus.COMPLETED
        assert len(h3_calls(tmp_path)) == 1
        if graph_owned:
            assert graph.get(run['id'])['status'] == 'succeeded'
    finally:
        rig.worker.shutdown()


@pytest.mark.parametrize('available', [None, 95.0])
def test_h3_admission_cannot_bypass_memory_check(tmp_path, monkeypatch, available):
    rig = build_h3(tmp_path)
    rig.settings.runtime['check_system_memory'] = False
    monkeypatch.setattr('storyagent.media.worker.system_available_gib', lambda: available)
    monkeypatch.setattr(rig.worker, '_external_rendering', lambda: set())
    try:
        rec = rig.submit(job(MediaKind.VIDEO_AV, 'h3-test', {'prompt': 'a lake'}))
        assert rig.worker.tick() == 0
        waiting = rig.ledger.get_job(rec.id)
        assert waiting.status is JobStatus.QUEUED and waiting.attempt == 0
        assert not h3_calls(tmp_path)
    finally:
        rig.worker.shutdown()
