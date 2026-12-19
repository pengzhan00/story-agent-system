from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from storyagent import script_text
from storyagent.agents import AgentRunner
from storyagent.agents.craft import writing_vars
from storyagent.agents.registry import AgentSpecError, load_specs, with_overrides
from storyagent.agents.runner import language_name
from storyagent.config import Settings
from storyagent.db import Database
from storyagent.i18n import LocaleError, get_catalog
from storyagent.llm import LLMError, LLMRouter
from storyagent.media.ledger import Ledger
from storyagent.media.specs import SpecStore
from storyagent.pipelines import settings_for
from storyagent.projects import ProjectStore
from storyagent.story import StoryStore

from . import detail, keyframe
from .progress import RunProgress, stage_key
from .stages import STAGE_FUNCS, Ctx, Progress, StageError, WorkflowCancelled
from .state import SEASON_STAGES, SERIES_STAGES, WorkflowState, WorkflowStateError

log = logging.getLogger(__name__)

PROGRESS_SECONDS = 1.0     # how often a running run writes its progress (the lease is renewed at the same time)


class _EpisodeProgress:
    """Progress sink of one stage inside a run over several episodes: bars are keyed ``script@2``."""

    def __init__(self, inner: Progress, episode: int, several: bool) -> None:
        self.inner, self.episode, self.several = inner, episode, several

    def key(self, stage: str) -> str:
        return stage_key(stage, self.episode) if self.several and stage not in SERIES_STAGES + SEASON_STAGES else stage

    def __call__(self, stage: str, done: int, total: int, msg: str) -> None:
        self.inner(self.key(stage), done, total, msg)

    def set_weight(self, stage: str, units: float) -> None:
        hook = getattr(self.inner, "set_weight", None)
        if callable(hook):
            hook(self.key(stage), units)


class WorkflowEngine:
    def __init__(
        self, settings: Settings, db: Database, router: LLMRouter | None = None, *, agents: AgentRunner | None = None,
        spec_store: SpecStore | None = None,
    ) -> None:
        self.settings, self.db = settings, db
        self.router = router or LLMRouter(settings, db)
        self.agents = agents or AgentRunner(settings, self.router)
        self.store, self.state, self.projects = StoryStore(db), WorkflowState(db), ProjectStore(db, settings)
        self.spec_store = spec_store or SpecStore(db, settings, Ledger(db, settings))
        self.adapters: Any = None      # the worker's adapter registry: lets `produce` see what is not running
        self._media_waiters: dict[object, set[str]] = {}
        self._media_wait_lock = threading.Lock()

    @contextmanager
    def waiting_on_media(self, ids: set[str]) -> Iterator[None]:
        """Expose only the concrete dependencies of in-flight runs to a draining worker."""
        token = object()
        with self._media_wait_lock:
            self._media_waiters[token] = set(ids)
        try:
            yield
        finally:
            with self._media_wait_lock:
                self._media_waiters.pop(token, None)

    def pending_media_jobs(self) -> set[str]:
        with self._media_wait_lock:
            return {jid for ids in self._media_waiters.values() for jid in ids}

    def agents_for(self, project: Any) -> AgentRunner:
        """The project's own edits to some agent prompts (``settings['agents']``) layered over the shared specs;
        without any, the shared runner is used unchanged."""
        overrides = (getattr(project, "settings", None) or {}).get("agents") or {}
        if not overrides:
            return self.agents
        return AgentRunner(self.settings, self.router, specs=with_overrides(load_specs(self.settings), overrides))

    def stages_to_run(self, project_id: int, requested: list[str] | None, episode: int = 1) -> list[str]:
        """``None`` = resume: every stage that is not completed (stale ones included), in pipeline order."""
        return self.state.pending_stages(project_id, requested, episode)

    def review_script(self, project_id: int, episode: int = 1) -> dict[str, Any]:
        """Ask the script editor agent to critique the current script (on demand; nothing is stored or changed)."""
        project = self.projects.get(project_id)
        script = self.store.get_script(project_id, episode)
        if not script or not script["acts"]:
            raise WorkflowStateError("the script stage has not produced a script yet")
        chars = [{"name": c["name"], "role": c["role"], "personality": c["personality"]}
                 for c in self.store.list_characters(project_id)]
        # the editor reads the script as text: given the stored structure as JSON it "finds" syntax errors in it
        try:
            labels = get_catalog(project.content_language)
        except LocaleError:                 # a content language the interface has no texts for
            labels = get_catalog("en")
        text = script_text.render(script["title"], script["synopsis"], script["acts"], labels.t)
        plan = self.state.get_data(project_id, "plan") or {}
        profile = self.settings.delivery_profile(project.delivery_profile)
        craft = writing_vars(self.settings, project.kind, str(plan.get("genre") or project.genre or ""),
                             vertical=int(profile["height"]) > int(profile["width"]), rating=project.rating)
        runner = self.agents_for(project)
        language = language_name(project.content_language)
        story = dict(runner.run("reviewer.script", {
            "language": language, "script": text, "characters": json.dumps(chars, ensure_ascii=False), **craft},
            project_id=project_id).data)
        results = [("story", story)]
        # the package: the story together with every shot card and the fixed descriptions, read by reviewers who each
        # look at one thing (continuity, whether it can be produced, whether the intensity matches the rating)
        cards = any(sh.get("detail") for act in script["acts"] for sc in act.get("scenes", [])
                    for sh in sc.get("shots", []))
        if cards:
            package = detail.package_text(script["title"], script["acts"])
            by_name = {c["name"]: c for c in self.store.list_characters(project_id)}
            anchors = {n: detail.anchor_of(self.state, project_id, "character", n) for n in by_name}
            anchors.update({f"place:{loc['name']}": detail.anchor_of(self.state, project_id, "location", loc["name"])
                            for loc in self.store.list_locations(project_id)})
            shared = {"language": language, "package": package, **craft}
            lenses: list[tuple[str, dict[str, Any]]] = [
                ("continuity", {"anchors": json.dumps(anchors, ensure_ascii=False),
                                "characters": json.dumps(chars, ensure_ascii=False)}),
                ("producible", {"anchors": json.dumps(anchors, ensure_ascii=False),
                                "tool_notes": keyframe.guide(with_references=True)})]
            if project.rating != "general":
                lenses.append(("rating", {}))
            for lens, extra in lenses:
                results.append((lens, dict(runner.run(f"reviewer.{lens}", {**shared, **extra},
                                                      project_id=project_id).data)))
        return detail.merge_reviews(results)

    def translate_lines(self, project_id: int, lines: Sequence[str], target: str) -> list[str]:
        """Subtitle lines into ``target`` (a language code) by the translator agent; one text out per text in."""
        project = self.projects.get(project_id)
        data = self.agents_for(project).run("subtitle.translate", {
            "source": language_name(project.content_language), "target": language_name(target),
            "lines": json.dumps(list(lines), ensure_ascii=False)}, project_id=project_id).data
        return [str(x) for x in data.get("translations", [])]

    def run_stage(
        self, project_id: int, stage: str, params: dict[str, Any] | None = None, *, progress: Progress | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        episode = int((params or {}).get("episode") or 1)
        project = self.projects.get(project_id)
        ctx = Ctx(
            settings_for(self.settings, project.pipeline, project.settings.get("pipeline_models")), self.db, self.store,
            self.state, self.agents_for(project), self.projects, project,
            dict(params or {}), progress or (lambda *_: None), cancelled or (lambda: False), self.spec_store, stage,
            media_wait=self.waiting_on_media, adapters=self.adapters,
        )
        before = next(s for s in self.state.stages(project_id, episode) if s["stage"] == stage)
        self.state.set_stage(project_id, stage, "running", episode=episode)
        if progress:
            progress(stage, 0, 0, "")           # the stage is visibly running before its first item completes
        try:
            summary = STAGE_FUNCS[stage](ctx)
        except WorkflowCancelled:
            self.state.set_stage(project_id, stage, "failed", error_code="cancelled", episode=episode)
            raise
        except LLMError as exc:
            self.state.set_stage(project_id, stage, "failed", error_code=f"llm.{exc.code}", error_message=exc.message,
                                 episode=episode)
            raise
        except (StageError, AgentSpecError) as exc:
            code = exc.code if isinstance(exc, StageError) else "agent_spec"
            # what the stage did get done (which jobs failed, what was skipped) stays readable on the failed stage
            done = exc.params.get("summary") if isinstance(exc, StageError) else None
            self.state.set_stage(project_id, stage, "failed", error_code=f"workflow.{code}", error_message=str(exc),
                                 summary=done if isinstance(done, dict) else None, episode=episode)
            raise
        except Exception as exc:
            log.exception("workflow stage %s failed", stage)
            self.state.set_stage(project_id, stage, "failed", error_code="internal", error_message=str(exc),
                                 episode=episode)
            raise
        if summary.get("kept") and before["status"] in ("completed", "stale", "failed"):
            # the stage changed nothing (a rewrite waits as a proposal): it stands as it stood, nothing goes stale
            self.state.set_stage(project_id, stage, before["status"], error_code=before["error_code"],
                                 error_message=before["error_message"], episode=episode, outdate=False)
            return summary
        keep_downstream = bool((params or {}).get("keep_downstream"))
        self.state.set_stage(project_id, stage, "completed", summary=summary, episode=episode,
                             outdate=not keep_downstream)
        return summary

    def plan(self, project_id: int, stages: list[str] | None, params: dict[str, Any] | None) -> tuple[
            list[tuple[int, str]], bool]:
        """(episode, stage) pairs a run does, and whether it covers several episodes."""
        return (self.state.plan(project_id, stages, params),
                len(self.state.episodes_for(project_id, params)) > 1)

    def run(
        self, project_id: int, stages: list[str] | None = None, params: dict[str, Any] | None = None, *,
        progress: Progress | None = None, cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, dict[str, Any]]:
        params = dict(params or {})
        plan, several = self.plan(project_id, stages, params)
        first = self.state.episodes_for(project_id, params)[0]
        out: dict[str, dict[str, Any]] = {}
        # a full run is left alone for hours: a few failed pictures do not stop the film (the cut uses what there
        # is and reports the rest), and an episode whose film could not be cut does not stop the episodes after it.
        # A story stage that fails still stops the run: the next episode is written from this one.
        keep_going = bool(params.get("keep_going", params.get("full")))
        uncut: list[StageError] = []
        for ep, stage in plan:
            sink = _EpisodeProgress(progress, ep, several) if progress else None
            key = stage_key(stage, ep) if several and ep else stage
            try:
                out[key] = self.run_stage(
                    project_id, stage, {**params, "episode": ep or first}, progress=sink, cancelled=cancelled)
            except StageError as exc:
                if not keep_going or exc.code not in ("produce_failed", "compose_failed"):
                    raise
                if exc.code == "compose_failed":
                    uncut.append(exc)
                done = exc.params.get("summary")
                out[key] = dict(done) if isinstance(done, dict) else {}   # some jobs failed, the rest is made
                if exc.code == "produce_failed" and not (out[key].get("made") or out[key].get("reused")):
                    raise                         # nothing was made at all: there is no film to cut from nothing
        if uncut:
            raise uncut[0]                        # an episode did not get its film: the run says so
        return out

    # -- queue execution (called by the worker) -------------------------------------------------------
    def execute_run(self, run: dict[str, Any], owner: str, lease_seconds: float, beat_seconds: float) -> None:
        run_id, pid = run["id"], run["project_id"]
        plan, several = self.plan(pid, run["stages"] or None, run["params"])
        tracker = RunProgress([stage_key(s, ep) if several and ep else s for ep, s in plan])
        cancel, lost, stop = threading.Event(), threading.Event(), threading.Event()

        def beat() -> None:
            while not stop.wait(min(beat_seconds, PROGRESS_SECONDS)):
                owned, cancel_req = self.state.heartbeat(run_id, owner, lease_seconds, tracker.snapshot())
                if not owned:
                    lost.set()
                    return
                if cancel_req:
                    cancel.set()

        class Reporter:
            """Callable progress sink that also lets a stage reshape its weight (``Ctx.hint_weight``)."""

            @staticmethod
            def __call__(stage: str, done: int, total: int, msg: str) -> None:
                tracker.update(stage, done, total, msg)

            @staticmethod
            def set_weight(stage: str, units: float) -> None:
                tracker.set_weight(stage, units)

        progress = Reporter()

        def end(status: str, **error: str) -> None:
            tracker.finish(status)
            self.state.finish(run_id, status, progress=tracker.snapshot(), **error)

        t = threading.Thread(target=beat, daemon=True, name=f"wf-hb-{run_id[:6]}")
        t.start()
        self.state.heartbeat(run_id, owner, lease_seconds, tracker.snapshot())   # the bar exists from the start
        try:
            self.run(pid, run["stages"] or None, run["params"], progress=progress,
                     cancelled=lambda: cancel.is_set() or lost.is_set())
            if not lost.is_set():
                end("completed")
        except WorkflowCancelled:
            if not lost.is_set():
                end("cancelled")
        except LLMError as exc:
            end("failed", error_code=f"llm.{exc.code}", error_message=exc.message)
        except StageError as exc:
            end("failed", error_code=f"workflow.{exc.code}", error_message=str(exc))
        except Exception as exc:  # noqa: BLE001 - already recorded on the stage
            end("failed", error_code="internal", error_message=str(exc))
        finally:
            stop.set()
            t.join(timeout=5)
