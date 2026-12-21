"""Role -> (backend, model) routing, structured output with validation + repair, and the call audit log."""
from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from storyagent.config import Settings
from storyagent.config.settings import LLMBackend
from storyagent.content import digest_text, project_rating
from storyagent.db import Database

from . import overrides
from .backends import ChatResult, LLMBackendClient, build_client
from .errors import LLMError
from .jsonfix import parse_object
from .schema import validate

log = logging.getLogger(__name__)



def backend_is_local(backend: LLMBackend) -> bool:
    """A backend on this computer: ``local = true/false`` in its table decides, else its address must be loopback."""
    if "local" in backend.options:
        return bool(backend.options["local"])
    host = urlparse(backend.url).hostname or ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    try:
        return all(ipaddress.ip_address(info[4][0]).is_loopback for info in socket.getaddrinfo(host, None))
    except (OSError, ValueError):
        return False


TRANSCRIPT_CAP = 200_000     # characters kept per prompt / answer in generation_logs (a safety cap, not a summary)
JSON_RULES = (
    "Respond with ONE valid JSON object and nothing else: no markdown, no code fences, no commentary. "
    "Keep every string on one line (use \\n for line breaks)."
)


def _lease_dir(home: Path) -> Path:
    return home / "run" / "llm_leases"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "pid="],
            capture_output=True, text=True, timeout=2, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return bool(res.stdout.strip())


def active_llm_services(home: Path, *, max_age_sec: float = 1800.0) -> set[str]:
    """Return service names (e.g. ``omlx``, ``ollama``) with an active in-flight LLM call."""
    lease_dir = _lease_dir(home)
    if not lease_dir.is_dir():
        return set()
    now = time.time()
    active: set[str] = set()
    for p in lease_dir.glob("*.lease"):
        try:
            data = json.loads(p.read_text())
            pid = int(data.get("pid", 0))
            started = float(data.get("started_at", 0.0))
            svc = str(data.get("service", "")).strip()
        except (OSError, ValueError, TypeError):
            p.unlink(missing_ok=True)
            continue
        if not svc or (now - started) > max_age_sec or not _pid_alive(pid):
            p.unlink(missing_ok=True)
            continue
        active.add(svc)
    return active


class LLMRouter:
    """``router.json("writer", system, prompt, schema=...)`` -> validated dict.

    Backends are created lazily from ``settings.llm_backends``; tests inject ``clients``.
    """

    def __init__(
        self, settings: Settings, db: Database | None = None, *, clients: Mapping[str, LLMBackendClient] | None = None,
        on_call: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.settings, self.db, self.on_call = settings, db, on_call
        self.heavy_wait_sec = float(settings.runtime.get("llm_wait_for_heavy_sec", 900))
        self._clients: dict[str, LLMBackendClient] = dict(clients or {})
        self._models: dict[str, list[str]] = {}

    # -- plumbing -----------------------------------------------------------------------------
    def client(self, backend: str) -> LLMBackendClient:
        spec = self.settings.llm_backends.get(backend)
        if spec is None:
            raise LLMError("no_backend", f"unknown LLM backend {backend!r}", backend=backend)
        service = self.settings.services.get(spec.service) if spec.service else None
        if service is not None and not service.enabled:
            raise LLMError("backend_disabled", f"LLM backend {backend!r} is disabled", backend=backend)
        if backend not in self._clients:
            self._clients[backend] = build_client(spec)
        return self._clients[backend]

    def rating_of(self, project_id: int | None, rating: str = "") -> str:
        """The rating a call is made under: the project's, or ``rating`` when that is higher (a wiki answer built from a
        restricted note carries no project but the note's rating)."""
        base = project_rating(self.db, project_id) if self.db is not None and project_id is not None else ""
        return self.settings.content.higher(base, rating) if rating else base

    def resolve(
        self, role: str, override_model: str = "", project_id: int | None = None, rating: str = ""
    ) -> tuple[str, str, dict[str, Any]]:
        """(backend, model, params): a model named by the call wins, then the project's choice, then the model the
        project's rating routes the role to (``[llm.ratings.X]``), then the global choice made on the screen, then
        ``llm.toml``."""
        r = self.settings.llm_role(role)
        backend, model, params = r.backend, r.model, dict(r.params)
        routed = None
        if self.db is not None:
            routed = self.settings.llm_route(self.rating_of(project_id, rating), role)
            chosen = overrides.get(self.db, role, project_id)
            if routed is not None and (chosen is None or chosen.scope == overrides.GLOBAL):
                chosen = None
            if chosen is not None and chosen.backend in self.settings.llm_backends:
                backend, model, routed = chosen.backend, chosen.model, None
        if routed is not None:
            backend, model, params = routed.backend, routed.model, {**params, **routed.params}
        return backend, override_model or model, params

    def check_local(self, backend: str, project_id: int | None, rating: str = "") -> None:
        """A rating that never leaves this computer (``allow_remote = false``) is refused a backend that is not."""
        if self.db is None or (project_id is None and not rating):
            return
        policy = self.settings.content.policy(self.rating_of(project_id, rating))
        if not policy.allow_remote and not backend_is_local(self.settings.llm_backends[backend]):
            raise LLMError("remote_forbidden", f"backend {backend!r} is not on this computer and rating "
                           f"{policy.name!r} is never sent away", backend=backend, rating=policy.name)

    def available(self, backend: str, refresh: bool = False) -> list[str]:
        if refresh or backend not in self._models:
            self._models[backend] = self.client(backend).list_models()
        return self._models[backend]

    def check_role(self, role: str, project_id: int | None = None, *, refresh: bool = True) -> tuple[str, str]:
        """Fail early with a useful message when the model a role names (for this project, when given) is not
        installed on its backend."""
        backend, model, _ = self.resolve(role, project_id=project_id)
        have = self.available(backend, refresh=refresh)
        if have and model not in have and not any(m.split(":")[0] == model.split(":")[0] and ":" not in model
                                                  for m in have):
            raise LLMError("model_missing", f"{model} is not available on {backend}", model=model, backend=backend,
                           available=", ".join(have[:8]))
        return backend, model

    def _log(
        self, role: str, backend: str, project_id: int | None, prompt: str, res: ChatResult | None, *,
        system: str = "", label: str = "", rating: str = "",
    ) -> None:
        rec = {
            "project_id": project_id, "agent": role, "model": res.model if res else "",
            "prompt": prompt[:TRANSCRIPT_CAP],
            "response": (res.text if res else "")[:TRANSCRIPT_CAP], "tokens_in": res.tokens_in if res else 0,
            "tokens_out": res.tokens_out if res else 0, "duration_ms": res.duration_ms if res else 0,
            "system": system[:TRANSCRIPT_CAP], "label": label,
        }
        if self._keeps_no_text(project_id, rating):     # a restricted rating: a digest and the length, not the words
            for key in ("prompt", "response", "system"):
                rec[key] = digest_text(str(rec[key]))
        if self.on_call:
            self.on_call({**rec, "backend": backend})
        if self.db is not None:
            try:
                self.db.conn.execute(
                    "INSERT INTO generation_logs(project_id, agent, model, prompt, response, tokens_in, tokens_out,"
                    " duration_ms, system, label) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (rec["project_id"], rec["agent"], rec["model"], rec["prompt"], rec["response"], rec["tokens_in"],
                     rec["tokens_out"], rec["duration_ms"], rec["system"], rec["label"]),
                )
            except Exception:  # the audit log must never break generation  # noqa: BLE001
                log.warning("could not write generation_logs", exc_info=True)

    def _keeps_no_text(self, project_id: int | None, rating: str = "") -> bool:
        if self.db is None or (project_id is None and not rating):
            return False
        try:
            return not self.settings.content.policy(self.rating_of(project_id, rating)).log_prompts
        except Exception:  # the audit log must never break generation  # noqa: BLE001
            return False

    def _heavy_jobs_running(self) -> int:
        if self.db is None:
            return 0
        row = self.db.conn.execute(
            "SELECT COUNT(*) AS n FROM media_jobs WHERE status='running' AND heavy=1").fetchone()
        return int(row["n"])

    def _wait_for_heavy(self) -> None:
        """A model that fits next to a light job does not fit next to a heavy one: hold the call (or refuse it)."""
        if self._heavy_jobs_running() == 0:
            return
        deadline = time.monotonic() + max(self.heavy_wait_sec, 0.0)
        while self._heavy_jobs_running() > 0:
            if time.monotonic() >= deadline:
                raise LLMError("heavy_busy", "a heavy media job is running; the language model must wait for it")
            time.sleep(min(2.0, max(deadline - time.monotonic(), 0.05)))

    # -- calls --------------------------------------------------------------------------------
    def chat(
        self, role: str, prompt: str, *, system: str = "", project_id: int | None = None, model: str = "",
        schema: dict[str, Any] | None = None, label: str = "", rating: str = "", **opts: Any,
    ) -> ChatResult:
        self._wait_for_heavy()
        backend, model_name, params = self.resolve(role, model, project_id, rating)
        self.check_local(backend, project_id, rating)
        merged = {"temperature": 0.7, "max_tokens": 4096, **params, **opts}
        client = self.client(backend)
        spec = self.settings.llm_backends.get(backend)
        if spec is not None and spec.service and self.settings.launch.get(spec.service, {}).get("auto_start"):
            from storyagent.launcher import Launcher, LaunchError

            try:
                st = Launcher(self.settings).ensure_running(spec.service)
            except LaunchError as exc:
                raise LLMError("unreachable", f"cannot start {spec.service}: {exc.detail or exc.code}",
                               backend=backend, service=spec.service) from exc
            if st.state == "failed":
                raise LLMError("unreachable", f"{spec.service} failed to start: {st.detail}",
                               backend=backend, service=spec.service)
        with self._service_lease(spec.service if spec is not None else ""):
            res = client.chat(
                model_name, system, prompt, temperature=float(merged["temperature"]),
                max_tokens=int(merged["max_tokens"]), num_ctx=merged.get("num_ctx"), schema=schema,
                timeout=merged.get("timeout"),
            )
        self._log(role, backend, project_id, prompt, res, system=system, label=label, rating=rating)
        return res

    @contextlib.contextmanager
    def _service_lease(self, service: str) -> Iterator[None]:
        if not service:
            yield
            return
        lease_dir = _lease_dir(self.settings.home)
        lease_dir.mkdir(parents=True, exist_ok=True)
        path = lease_dir / f"{service}.{os.getpid()}.{threading.get_ident()}.lease"
        path.write_text(json.dumps({"service": service, "pid": os.getpid(), "started_at": time.time()}))
        try:
            yield
        finally:
            path.unlink(missing_ok=True)

    def json(
        self, role: str, prompt: str, *, system: str = "", schema: dict[str, Any] | None = None,
        project_id: int | None = None, attempts: int = 3, **opts: Any,
    ) -> dict[str, Any]:
        """A validated JSON object. Sloppy-but-fixable output is repaired locally; invalid output is sent back to the
        model once per attempt together with what was wrong. ``LLMError('bad_output')`` after ``attempts``."""
        sys_prompt = (system + "\n\n" if system else "") + JSON_RULES
        opts.setdefault("temperature", 0.3)
        current, last_problem, last_text = prompt, "", ""
        for attempt in range(attempts):
            res = self.chat(role, current, system=sys_prompt, project_id=project_id, schema=schema, **opts)
            last_text = res.text
            obj = parse_object(res.text)
            if obj is None:
                last_problem = "the output was not a JSON object" + (" (it was cut off by the token limit)"
                                                                      if res.truncated else "")
            elif schema is None:
                return obj
            else:
                obj, problems = validate(obj, schema)
                if not problems:
                    return obj
                last_problem = "; ".join(problems[:6])
                if res.truncated and attempt == attempts - 1:
                    break
            log.info("llm json attempt %d for %s failed: %s", attempt + 1, role, last_problem)
            current = (f"{prompt}\n\nYour previous answer was rejected: {last_problem}.\n"
                       f"Answer again with the complete, valid JSON object.")
        raise LLMError("bad_output", last_problem, role=role, detail=last_problem, raw=last_text[:400])

    def text(self, role: str, prompt: str, *, system: str = "", project_id: int | None = None, **opts: Any) -> str:
        return self.chat(role, prompt, system=system, project_id=project_id, **opts).text


def schema_hint(schema: dict[str, Any]) -> str:
    """Compact rendering of a schema for the prompt (models without constrained decoding need to see it)."""
    return json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
