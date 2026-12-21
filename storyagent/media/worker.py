"""The worker: turns queued ledger jobs into stored, verified assets.

One process can run many jobs (a heavy one plus a few light ones, per ``broker.can_start``); several
workers may share one database because every state change is an atomic ledger transaction.

Durability: a running job holds a time-limited lease that a heartbeat thread renews. If the process
dies, the lease expires, ``Ledger.requeue_expired`` hands the job to the next worker, which re-attaches
to the external work (e.g. a Phosphene queue entry) when the adapter supports it, or resubmits.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import socket
import threading
import time
import traceback
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from storyagent.config import Settings
from storyagent.config.reload import fingerprint
from storyagent.db import Database
from storyagent.domain.errors import ErrorCode
from storyagent.util import new_id

from . import compliance, gate
from .assetrefs import Resolver
from .broker import CaffeinateGuard, WaitReason, select_next, system_available_gib
from .contracts import (
    Adapter,
    AdapterError,
    ArtifactSpec,
    JobContext,
    JobRecord,
    ResourceDeferred,
)
from .ledger import Ledger, NewAsset
from .llm_resident import ResidentLLMProbe, build_probes
from .probe import probe
from .registry import AdapterRegistry

if TYPE_CHECKING:
    from storyagent.workflow import WorkflowEngine

log = logging.getLogger(__name__)

_MEDIA_EXT = {
    ".mp4", ".mov", ".mkv", ".webm", ".wav", ".mp3", ".m4a", ".flac", ".ogg", ".png", ".jpg", ".jpeg", ".webp",
}
_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
BEAT_FILE = ("run", "worker.json")      # under the home folder: the sign that a worker is scheduling
BEAT_EVERY = 10.0                       # seconds between two signs


def beat_path(settings: Settings) -> Path:
    return Path(settings.home).joinpath(*BEAT_FILE)


def worker_age(settings: Settings, now: float | None = None) -> float | None:
    """Seconds since a worker of this installation last said it is scheduling; ``None`` = none has said so. The API
    and the worker share no process and no call: this small file next to the database is how the API can tell a run
    it queues will be picked up (``workflow/preflight.py``)."""
    try:
        said = float(json.loads(beat_path(settings).read_text()).get("at", 0))
    except (OSError, ValueError, AttributeError):
        return None
    return max((now if now is not None else time.time()) - said, 0.0)
_TRANSIENT_POLL_FAILURES = 3


class Worker:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        registry: AdapterRegistry,
        *,
        ledger: Ledger | None = None,
        probes: Sequence[ResidentLLMProbe] | None = None,
        owner: str | None = None,
        max_threads: int | None = None,
        workflow: WorkflowEngine | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.registry = registry
        self.ledger = ledger or Ledger(db, settings)
        self._auto_probes = probes is None
        self.probes = list(probes) if probes is not None else build_probes(settings)
        self.resolver = Resolver(settings, self.ledger)
        self.owner = owner or f"{socket.gethostname()}:{os.getpid()}:{new_id()[:6]}"
        self._max_threads = max_threads or int(settings.runtime.get("max_light_jobs", 2)) + 2
        self._pool = ThreadPoolExecutor(max_workers=self._max_threads, thread_name_prefix="media-job")
        self._futures: dict[str, Future[None]] = {}
        self._workflow = workflow
        self._wf_max = int(settings.runtime.get("max_workflow_runs", 1))
        self._wf_pool = ThreadPoolExecutor(max_workers=max(self._wf_max, 1), thread_name_prefix="workflow-run")
        self._wf_futures: dict[str, Future[None]] = {}
        self._stop = threading.Event()
        self._paused = threading.Event()          # only in-flight workflow dependencies may be claimed during restart
        self._claim_lock = threading.Lock()       # pause and registering an in-flight job are one boundary
        self._lease = float(settings.runtime.get("lease_seconds", 60))
        self._beat = float(settings.runtime.get("heartbeat_seconds", 15))
        self._external_checked = 0.0
        self._external_running: set[str] = set()
        self._said = 0.0

    # -- scheduling ---------------------------------------------------------------------------
    def tick(self) -> int:
        """One scheduling pass. Returns the number of jobs started."""
        led = self.ledger
        led.requeue_expired()
        self._futures = {j: f for j, f in self._futures.items() if not f.done()}
        self._wf_futures = {r: f for r, f in self._wf_futures.items() if not f.done()}
        if not self._paused.is_set():
            from storyagent.control.graph import GraphStore
            from storyagent.projects import ProjectStore

            GraphStore(self.settings, self.db, led).tick()
            if self.db.conn.execute("SELECT 1 FROM pending_file_deletes LIMIT 1").fetchone() is not None:
                ProjectStore(self.db, self.settings).flush_pending_deletes()
        started = 0
        while len(self._futures) < self._max_threads:
            allowed = self._restart_dependencies() if self._paused.is_set() else None
            queued = led.queued(ids=allowed)
            if not queued:
                break
            policy = self.settings.llm_unload_policy
            resident = self._resident() if policy == "ask" and any(j.heavy for j in queued) else []
            check_memory = (self.settings.runtime.get("check_system_memory", True)
                            or any(j.provider == "h3" for j in queued))
            available = system_available_gib() if check_memory else None
            if check_memory:
                graph_jobs = {r[0] for r in self.db.conn.execute(
                    "SELECT job_id FROM control_nodes WHERE status='running' AND job_id IS NOT NULL")}
                accelerated = {"demucs", "seedvc", "cosyvoice", "acestep", "drawthings", "mflux",
                               "comfy", "phosphene", "h3", "h3image"}
                local_gpu = {j.id for j in queued if (j.id in graph_jobs or j.provider == "h3") and
                             (j.heavy or j.provider in accelerated) and j.provider != "fake"}
                external = self._external_rendering() if local_gpu else set()
                active_gpu = any(j.heavy or j.provider in accelerated for j in led.running())
                blocked = {j.id for j in queued if j.id in local_gpu
                           and (available is None or external or active_gpu)}
                for jid in blocked:
                    led.note_waiting(jid, "heavy_busy" if external or active_gpu else "system_memory")
                queued = [j for j in queued if j.id not in blocked]
                if not queued:
                    break
            job, waiting = select_next(queued, led.running(), self.settings, resident_llms=resident,
                                       available_gib=available)
            if job is None and policy == "auto" and not any(r.heavy for r in led.running()):
                mem_blocked = [
                    j for j in queued
                    if waiting.get(j.id) == WaitReason.SYSTEM_MEMORY and (j.heavy or j.provider == "h3")
                ]
                if mem_blocked and self._release_idle_services(mem_blocked[0], lambda *_a, **_kw: None) > 0:
                    available = system_available_gib() if check_memory else available
                    job, waiting = select_next(queued, led.running(), self.settings, resident_llms=resident,
                                               available_gib=available)
            for jid, reason in waiting.items():
                led.note_waiting(jid, reason.value)
            if job is None:
                break
            # pause() is called from the restart watcher, possibly while resource probes were running.
            with self._claim_lock:
                if self._paused.is_set() and job.id not in self._restart_dependencies():
                    continue
                claimed = led.claim(job.id, self.owner, self._lease)
                if claimed is None:
                    continue
                self._futures[claimed.id] = self._pool.submit(self._run, claimed)
                started += 1
        return started if self._paused.is_set() else started + self._tick_workflow()

    def _external_rendering(self) -> set[str]:
        """Observe external queues, never stop them. Cached to bound scheduler overhead."""
        if time.monotonic() - self._external_checked < 3:
            return self._external_running
        from .adapters._http import ServiceClient

        busy: set[str] = set()
        own = {j.external_id for j in self.ledger.running() if j.external_id}
        for name, path in (("phosphene", "/status"), ("comfy", "/queue")):
            if name not in self.settings.services:
                continue
            try:
                body = ServiceClient(self.settings.service(name)).json("GET", path, timeout=1)
                if name == "phosphene":
                    current = body.get("current")
                    if current and (not isinstance(current, dict) or current.get("id") not in own):
                        busy.add(name)
                else:
                    queue = body.get("queue_running") or []
                    if any(not isinstance(row, list) or len(row) < 2 or str(row[1]) not in own for row in queue):
                        busy.add(name)
            except AdapterError:
                continue  # adapter validation reports an unreachable target before GPU submission
        self._external_checked, self._external_running = time.monotonic(), busy
        return busy

    def _restart_dependencies(self) -> list[str]:
        waiting = self._workflow.pending_media_jobs() if self._workflow is not None else set()
        return sorted(self.ledger.job_dependencies(sorted(waiting)))

    def _engine(self) -> WorkflowEngine:
        if self._workflow is None:
            from storyagent.workflow import WorkflowEngine  # deferred: the LLM layer is only built when a run exists

            self._workflow = WorkflowEngine(self.settings, self.db)
        if self._workflow.adapters is None:
            self._workflow.adapters = self.registry
        return self._workflow

    def _tick_workflow(self) -> int:
        """Story-workflow runs (LLM stages) share the worker but not the media job slots."""
        from storyagent.workflow import WorkflowState

        state = WorkflowState(self.db)
        for run_id in state.requeue_expired():
            log.warning("workflow run %s lost its worker; requeued", run_id)
        self._wf_futures = {r: f for r, f in self._wf_futures.items() if not f.done()}
        started = 0
        while len(self._wf_futures) < self._wf_max:
            with self._claim_lock:
                if self._paused.is_set():
                    break
                run = state.claim_next(self.owner, self._lease)
                if run is None:
                    break
                self._wf_futures[run["id"]] = self._wf_pool.submit(
                    self._engine().execute_run, run, self.owner, self._lease, self._beat)
                started += 1
        return started

    def reload_config(self, settings: Settings, registry: AdapterRegistry) -> None:
        """Swap in new configuration. Call it only while nothing runs: the jobs in flight use the old objects."""
        self.settings, self.registry = settings, registry
        self.ledger.settings = settings
        self.resolver = Resolver(settings, self.ledger)
        self._workflow = None                                  # rebuilt with the new settings on its next run
        if self._auto_probes:
            self.probes = build_probes(settings)

    def pause(self) -> None:
        """Stop new work; allow only dependencies of in-flight workflows so wait-restart can drain."""
        with self._claim_lock:
            self._paused.set()

    def resume(self) -> None:
        with self._claim_lock:
            self._paused.clear()

    def busy(self) -> int:
        """How many media jobs and workflow runs this worker is running right now."""
        with self._claim_lock:
            media = sum(not f.done() for f in self._futures.values())
            return media + sum(not f.done() for f in self._wf_futures.values())

    def _idle(self) -> bool:
        return all(f.done() for f in self._futures.values()) and all(f.done() for f in self._wf_futures.values())

    def say_alive(self) -> None:
        """Leave the sign that this worker is scheduling (at most every ``BEAT_EVERY`` seconds; never fails a pass)."""
        if time.monotonic() - self._said < BEAT_EVERY:
            return
        self._said = time.monotonic()
        try:
            path = beat_path(self.settings)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"owner": self.owner, "at": time.time()}))
        except OSError:
            log.debug("worker sign not written", exc_info=True)

    def run_forever(
        self, stop: threading.Event | None = None,
        reload: Callable[[], tuple[Settings, AdapterRegistry]] | None = None,
    ) -> None:
        """Schedule until ``stop``. With ``reload`` (a function that reads the configuration afresh), a change in the
        config folder is picked up between jobs: the worker waits until nothing runs, then swaps it in."""
        stop = stop or self._stop
        interval = float(self.settings.runtime.get("poll_interval_seconds", 2))
        seen = fingerprint(self.settings.config_dir)
        with CaffeinateGuard(bool(self.settings.runtime.get("caffeinate", True))):
            while not stop.is_set():
                try:
                    self.say_alive()
                    self.tick()
                    if reload is not None and self._idle():
                        now = fingerprint(self.settings.config_dir)
                        if now != seen:
                            seen = now
                            try:
                                self.reload_config(*reload())
                                log.info("configuration reloaded")
                            except Exception:
                                log.exception("configuration not reloaded: the old one stays until the next change")
                except Exception:
                    log.exception("scheduler pass failed")
                stop.wait(interval)
        self.shutdown()

    def shutdown(self) -> None:
        self._stop.set()
        self._pool.shutdown(wait=True)
        self._wf_pool.shutdown(wait=True)

    def drain(self, timeout: float = 30.0) -> bool:
        """Test/CLI helper: run until nothing is queued or running. False on timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.tick()
            if not self.ledger.queued() and not self.ledger.running() and not self._futures \
                    and not self._wf_futures and not self._workflow_pending():
                return True
            time.sleep(0.01)
        return False

    def _workflow_pending(self) -> bool:
        row = self.db.conn.execute(
            "SELECT 1 FROM workflow_runs WHERE status IN ('queued','running') LIMIT 1").fetchone()
        graph = self.db.conn.execute(
            "SELECT 1 FROM control_runs WHERE status IN ('queued','running') LIMIT 1").fetchone()
        return row is not None or graph is not None

    def _resident(self) -> list[str]:
        out: list[str] = []
        for p in self.probes:
            out.extend(p.resident())
        return out

    def _release_idle_services(self, job: JobRecord, log_event: Callable[..., None]) -> int:
        """Stop idle launcher-managed auto-start services that support port stop before a heavy job."""
        from storyagent.launcher import Launcher, LaunchError
        from storyagent.llm.router import active_llm_services

        active_providers = {j.provider for j in (*self.ledger.queued(), *self.ledger.running()) if j.id != job.id}
        active_providers.add(job.provider)
        active_providers.update(active_llm_services(self.settings.home))
        launcher = Launcher(self.settings)
        stopped = 0
        for name, spec in self.settings.launch.items():
            if name in active_providers or not spec.get("auto_start") or spec.get("stop") != "port":
                continue
            try:
                if launcher.status(name).state == "running":
                    launcher.stop(name, managed_only=True)
                    log_event("service_unloaded", service=name)
                    stopped += 1
            except (LaunchError, OSError):
                log.debug("could not stop idle service %s before heavy job %s", name, job.id, exc_info=True)
        return stopped

    # -- one job ------------------------------------------------------------------------------
    def _project(self, project_id: int | None) -> tuple[str, dict[str, Any], str]:
        default = self.settings.content.default_rating
        if project_id is None:
            return "_unassigned", {}, default
        row = self.db.conn.execute("SELECT slug, settings, rating FROM projects WHERE id=?",
                                   (project_id,)).fetchone()
        if row is None:
            return "_unassigned", {}, default
        return row["slug"], json.loads(row["settings"] or "{}"), row["rating"]

    def _run(self, job: JobRecord) -> None:
        led, stop_hb = self.ledger, threading.Event()
        cancel_flag, lost = threading.Event(), threading.Event()
        beat = threading.Thread(
            target=self._heartbeat, args=(job.id, stop_hb, cancel_flag, lost), daemon=True, name=f"hb-{job.id[:6]}"
        )
        beat.start()
        work_dir = self.settings.home / "work" / job.id
        failed = False
        try:
            self._execute(job, work_dir, cancel_flag, lost)
        except ResourceDeferred as e:
            # The adapter guarantees that no process/request was started. Keep the attempt and graph recoverable.
            stop_hb.set()
            if not lost.is_set():
                led.add_event(job.id, "submission_deferred", reason=e.reason.value, **e.details)
                if led.release(job.id, self.owner):
                    led.note_waiting(job.id, e.reason.value)
        except AdapterError as e:
            failed = True
            if not lost.is_set():
                led.fail(job.id, e.code, e.message, **e.params)
        except Exception as e:
            failed = True
            log.exception("job %s crashed", job.id)
            led.add_event(job.id, "crash", "error", trace=traceback.format_exc(limit=8))
            if not lost.is_set():
                led.fail(job.id, ErrorCode.INTERNAL, str(e), detail=str(e))
        finally:
            stop_hb.set()
            beat.join(timeout=5)
            if failed:
                self._keep_tool_log(job.id, work_dir)
            shutil.rmtree(work_dir, ignore_errors=True)

    @staticmethod
    def _stop_previous(adapter: Adapter, ext: str, job: JobRecord, ctx: JobContext) -> None:
        """Stop what an earlier attempt of this job left running (a lease lost over a sleep): a second heavy child
        next to the first would fight it for memory. Adapters only act on their own processes or requests."""
        try:
            adapter.cancel(ext, job, ctx)
        except Exception:                                  # best effort: the new attempt must still go on
            log.warning("could not stop the earlier attempt %s of job %s", ext, job.id, exc_info=True)

    def _keep_tool_log(self, job_id: str, work_dir: Path) -> None:
        """The scratch directory is always removed; a failed job's tool log is the one thing worth keeping."""
        src = work_dir / "tool.log"
        if not src.is_file():
            return
        try:
            dest = self.settings.logs_dir / "jobs"
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest / f"{job_id}.log")
        except OSError:
            log.warning("could not keep the tool log of job %s", job_id)

    def _heartbeat(self, job_id: str, stop: threading.Event, cancel: threading.Event, lost: threading.Event) -> None:
        while not stop.wait(self._beat):
            owned, cancel_req = self.ledger.heartbeat(job_id, self.owner, self._lease)
            if not owned:
                lost.set()
                return
            if cancel_req:
                cancel.set()

    def _execute(self, job: JobRecord, work_dir: Path, cancel_flag: threading.Event, lost: threading.Event) -> None:
        led, s = self.ledger, self.settings
        adapter = self.registry.get(job.provider)
        if adapter is None:
            raise AdapterError(ErrorCode.MISSING_TOOL, f"no adapter for provider {job.provider}", tool=job.provider)
        slug, project_settings, project_rating = self._project(job.project_id)
        work_dir.mkdir(parents=True, exist_ok=True)
        graph_node = self.db.conn.execute(
            "SELECT n.node_id,r.plan FROM control_nodes n JOIN control_runs r ON r.id=n.run_id WHERE n.job_id=?",
            (job.id,)).fetchone()
        if graph_node:
            from storyagent.control.catalog import descriptor

            frozen = next(n for n in json.loads(graph_node["plan"])["nodes"] if n["id"] == graph_node["node_id"])
            cap = descriptor(led.settings_for(job.project_id), job.kind.value)
            binding = next((b for b in cap["bindings"] if b["id"] == job.model_ref), None)
            if binding is None or binding["digest"] != frozen["binding_digest"]:
                raise AdapterError(ErrorCode.INVALID_PARAMS, "binding_changed")

        def log_event(event: str, level: str = "info", **data: Any) -> None:
            led.add_event(job.id, event, level, **data)

        if job.heavy and self.db.conn.execute("SELECT 1 FROM control_nodes WHERE job_id=?", (job.id,)).fetchone():
            from .broker import memory_snapshot

            log_event("resource_snapshot", snapshot=memory_snapshot())

        if job.provider in s.services and s.launch.get(job.provider, {}).get("auto_start"):
            from storyagent.launcher import Launcher, LaunchError

            try:
                st = Launcher(s).ensure_running(job.provider)
            except LaunchError as exc:
                raise AdapterError(ErrorCode.SERVICE_UNREACHABLE,
                                   f"cannot start {job.provider}: {exc.detail or exc.code}",
                                   service=job.provider) from exc
            if st.state == "failed":
                raise AdapterError(ErrorCode.SERVICE_UNREACHABLE,
                                   f"{job.provider} failed to start: {st.detail}",
                                   service=job.provider)

        # 1) gates: references, compliance, content, parameters, the adapter's own validation (media/gate.py; the
        #    look ahead of a run asks the same function before anything is queued)
        checked = gate.check(s, self.db, led, adapter, self.resolver, job, work_dir,
                             project_settings=project_settings, project_rating=project_rating, log=log_event)
        job, ctx, rating = checked.job, checked.ctx, checked.rating
        caps = adapter.capabilities()
        if checked.issues:
            first = checked.issues[0]
            raise AdapterError(first.code, first.message, **dict(first.params))

        # 2) optionally free memory held by resident LLMs and idle auto-start services
        if job.heavy and s.llm_unload_policy == "auto":
            for p in self.probes:
                gone = p.unload(p.resident())
                if gone:
                    log_event("llm_unloaded", backend=p.name, models=gone)
            self._release_idle_services(job, log_event)

        # 3-5) submit/poll/fetch/store, with one automatic seed retry when clip QC rejects a bad output
        graph_owned = self.db.conn.execute("SELECT 1 FROM control_nodes WHERE job_id=?", (job.id,)).fetchone()
        for qc_try in range(2):
            ext = job.external_id
            marks = [e["event"] for e in led.events(job.id)
                     if e["event"] in {"submission_started", "submission_deferred"}]
            uncertain = graph_owned and bool(marks) and marks[-1] == "submission_started"
            if graph_owned and ((not ext and uncertain) or (ext and not caps.supports_reattach)):
                raise AdapterError(ErrorCode.WORKER_LOST, "reconciliation_required")
            if ext and caps.supports_reattach and adapter.reattach(ext, job, ctx):
                log_event("reattached", external_id=ext)
            else:
                if graph_owned and ext:
                    raise AdapterError(ErrorCode.WORKER_LOST, "reconciliation_required")
                if ext:
                    log_event("resubmitting", "warning", previous=ext)
                    self._stop_previous(adapter, ext, job, ctx)
                if graph_owned:
                    log_event("submission_started")
                ext = adapter.submit(job, ctx)
                led.set_external_id(job.id, self.owner, ext)
                log_event("submitted", external_id=ext)

            # 4) poll
            model = s.models.get(job.model_ref)
            timeout = float(model.timeout_sec) if model else 3600.0
            t0, failures = time.monotonic(), 0
            while True:
                if lost.is_set():
                    self._stop_previous(adapter, ext, job, ctx)    # the job goes to another attempt: no lingering child
                    return
                if self._stop.is_set():
                    led.release(job.id, self.owner)
                    return
                if cancel_flag.is_set():
                    adapter.cancel(ext, job, ctx)
                    raise AdapterError(ErrorCode.CANCELLED)
                if time.monotonic() - t0 > timeout:
                    adapter.cancel(ext, job, ctx)
                    raise AdapterError(ErrorCode.TIMEOUT, f"timeout after {timeout:.0f}s", seconds=int(timeout))
                try:
                    prog = adapter.poll(ext, job, ctx)
                    failures = 0
                except AdapterError as e:
                    failures += 1
                    if not e.retryable or failures >= _TRANSIENT_POLL_FAILURES:
                        raise
                    log_event("poll_retry", "warning", code=e.code.value, attempt=failures)
                    self._stop.wait(caps.poll_interval_sec)
                    continue
                if prog.state == "failed":
                    raise prog.error or AdapterError(ErrorCode.WORKFLOW_FAILED, "adapter reported failure")
                owned, cancel_req = led.heartbeat(job.id, self.owner, self._lease, prog.fraction, prog.message)
                if not owned:
                    lost.set()
                    self._stop_previous(adapter, ext, job, ctx)
                    return
                if cancel_req:
                    cancel_flag.set()
                if prog.state == "succeeded":
                    break
                self._stop.wait(caps.poll_interval_sec)

            # 5) fetch, verify, store, record
            artifacts = adapter.fetch(ext, job, ctx)
            try:
                assets = self._store(job, artifacts, ctx, slug, project_settings, rating)
            except AdapterError as e:
                if (e.code is ErrorCode.OUTPUT_INVALID and qc_try == 0 and not graph_owned
                        and job.provider != "fake" and s.runtime.get("auto_qc_retry", True)):
                    log_event("qc_retry", "warning", reason=e.message, seed=job.seed)
                    job = replace(job, seed=(job.seed or 0) + 1, external_id=None)
                    continue
                raise
            led.complete(job.id, self.owner, assets)
            return

    # -- storing artifacts --------------------------------------------------------------------
    def _store(
        self, job: JobRecord, artifacts: Sequence[ArtifactSpec], ctx: JobContext, slug: str,
        project_settings: dict[str, Any], rating: str,
    ) -> list[NewAsset]:
        s = self.settings
        if not artifacts:
            raise AdapterError(ErrorCode.OUTPUT_MISSING, "adapter returned no artifacts")
        provenance = compliance.build_provenance(s, job, project_settings)
        out: list[NewAsset] = []
        warned_probe = False
        for art in artifacts:
            src = Path(art.path)
            if not src.is_file():
                raise AdapterError(ErrorCode.OUTPUT_MISSING, str(src), path=str(src))
            if src.stat().st_size == 0:
                raise AdapterError(ErrorCode.OUTPUT_INVALID, "empty file", path=str(src))
            kind = (art.kind or job.kind).value
            slot = art.slot or job.slot
            dest_dir = s.project_media_dir(slug, kind, job.shot_id, rating)
            dest_dir.mkdir(parents=True, exist_ok=True)
            name = f"{job.id}{'' if slot == job.slot else '.' + slot}{src.suffix.lower()}"
            dest = dest_dir / name
            if ctx.work_dir in src.parents:
                shutil.move(str(src), dest)
            else:
                shutil.copy2(src, dest)
            if (
                dest.suffix.lower() in _IMAGE_EXT
                and isinstance(job.inputs.get("mask_path"), str)
                and isinstance(job.inputs.get("source_asset_id"), str)
            ):
                from .inpaint import composite_with_mask, resolve_inpaint_paths

                base_path, mask_path = resolve_inpaint_paths(
                    s,
                    self.ledger,
                    project_id=job.project_id,
                    source_asset_id=str(job.inputs["source_asset_id"]),
                    mask_rel=str(job.inputs["mask_path"]),
                )
                raw_feather = job.inputs.get("feather_px")
                feather_px = 12 if raw_feather is None else int(raw_feather)
                composite_with_mask(
                    s,
                    base=base_path,
                    overlay=dest,
                    mask=mask_path,
                    out=dest,
                    feather_px=feather_px,
                )
            sha = hashlib.sha256()
            with dest.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    sha.update(chunk)
            meta: dict[str, Any] = dict(art.metadata)
            info = None
            if dest.suffix.lower() in _MEDIA_EXT:
                info = probe(s, dest)
                if info is None:
                    from .probe import find_tool

                    if find_tool(s, "ffprobe") is None:
                        if not warned_probe:
                            ctx.log("ffprobe_missing", "warning")
                            warned_probe = True
                    else:
                        dest.unlink(missing_ok=True)
                        raise AdapterError(ErrorCode.OUTPUT_INVALID, "unreadable media", path=str(dest))
                elif dest.suffix.lower() in _IMAGE_EXT and not (info.width and info.height):
                    # ffprobe names a file with a good signature and no picture (a truncated or wrong reply) a 0x0 image
                    dest.unlink(missing_ok=True)
                    raise AdapterError(ErrorCode.OUTPUT_INVALID, "image has no pixels", path=str(dest))
                elif job.provider != "fake" and s.runtime.get("auto_qc_check", True):
                    from storyagent.compose.qc import check_clip_quality

                    reason = check_clip_quality(s, kind, dest, info.duration_sec)
                    if reason is not None:
                        dest.unlink(missing_ok=True)
                        raise AdapterError(ErrorCode.OUTPUT_INVALID, reason, path=str(dest))
            out.append(
                NewAsset(
                    kind=kind, slot=slot, path=str(dest.relative_to(s.home)), sha256=sha.hexdigest(),
                    bytes=dest.stat().st_size,
                    duration_sec=info.duration_sec if info else None, width=info.width if info else None,
                    height=info.height if info else None, fps=info.fps if info else None,
                    has_audio=info.has_audio if info else None, metadata=meta, provenance=provenance,
                    rating=rating,
                )
            )
        return out


def run_once(worker: Worker, timeout: float = 600.0) -> bool:
    """Process everything currently queued, then return (``storyagent worker --once``)."""
    ok = worker.drain(timeout)
    worker.shutdown()
    return ok


def spawn(worker: Worker) -> tuple[threading.Thread, Callable[[], None]]:
    """Run the worker loop in a background thread (tests, embedded use). Returns (thread, stop)."""
    stop = threading.Event()
    t = threading.Thread(target=worker.run_forever, args=(stop,), daemon=True, name="media-worker")
    t.start()
    return t, stop.set
