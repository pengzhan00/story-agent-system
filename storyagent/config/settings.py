"""Settings loader.

Resolution order (later wins):
  1. packaged defaults   storyagent/config/defaults/*.toml
  2. user overrides      <config_dir>/*.toml   (config_dir = $STORY_AGENT_CONFIG_DIR or <home>/config)
  3. environment         STORY_AGENT_HOME, STORY_AGENT_LOCALE, STORY_AGENT_<SERVICE>_URL,
                         STORY_AGENT_LLM_UNLOAD_POLICY, STORY_AGENT_COMPLIANCE, STORY_AGENT_LEGACY_DB
  4. per project         ``projects.settings`` JSON (compliance, models.<ref> params) — applied by
                         ``compliance_for`` / ``media.params.resolve_params``

No other module may hard-code a path or port; ask ``Settings`` instead.
"""
from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from importlib import resources
from pathlib import Path
from typing import Any

from storyagent.domain import MediaKind, QualityTier

from .content import ContentConfig, build_content
from .genres import Genres, build_genres
from .grammar import Grammar, build_grammar
from .platforms import Platforms, build_platforms
from .setup import SetupConfig, build_setup
from .wiki import WikiConfig, build_wiki

ENV_HOME = "STORY_AGENT_HOME"
ENV_CONFIG_DIR = "STORY_AGENT_CONFIG_DIR"
ENV_LOCALE = "STORY_AGENT_LOCALE"
ENV_LEGACY_DB = "STORY_AGENT_LEGACY_DB"
ENV_UNLOAD = "STORY_AGENT_LLM_UNLOAD_POLICY"
ENV_COMPLIANCE = "STORY_AGENT_COMPLIANCE"
ENV_AUTH = "STORY_AGENT_AUTH"

DEFAULT_LOCALE = "zh-CN"
UNLOAD_POLICIES = ("never", "ask", "auto")
EXPLICIT_LABEL_MODES = ("off", "overlay", "both")
LLM_BACKEND_KINDS = ("ollama", "llamacpp", "openai_compat")
_CONFIG_FILES = ("services", "models", "delivery", "compliance", "recipes", "llm", "pipelines", "kinds", "genres",
                 "auth", "grammar", "platforms", "content", "wiki", "setup")
AUTH_MODES = ("off", "token")
CORE_KINDS = ("image.generate", "video.generate", "audio.tts", "audio.music", "compose.assemble")
BRIEF_QUESTIONS = ("seasons", "episodes", "episode_sec", "audience", "platform")
_VALID_KINDS = frozenset(k.value for k in MediaKind)
_VALID_TIERS = frozenset(t.value for t in QualityTier)
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


class ConfigError(ValueError):
    """Raised for invalid configuration; message is developer-facing."""


@dataclass(frozen=True)
class ServiceConfig:
    name: str
    url: str
    health_path: str = "/"
    probe_only: bool = False
    enabled: bool = True
    discovery_dir: str = ""

    @property
    def endpoint(self) -> str:
        if self.name == "phosphene" and self.enabled:
            from .service_discovery import phosphene_url
            return phosphene_url(self.url, self.discovery_dir)
        return self.url

    @property
    def health_url(self) -> str:
        return self.endpoint.rstrip("/") + self.health_path


@dataclass(frozen=True)
class ModelSpec:
    ref: str
    kind: str
    provider: str
    version: str = ""
    family: str = ""
    heavy: bool = False
    est_memory_gib: float = 0.0
    license_tag: str = ""
    commercial_ok: bool = True
    attribution: str = ""
    prompt_profile: str = "plain"
    prompt_language: str = ""        # "en": the model reads English prompts only ("" = any language)
    timeout_sec: int = 3600
    params: Mapping[str, Any] = field(default_factory=dict)
    tiers: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    extra: Mapping[str, Any] = field(default_factory=dict)  # e.g. train_template

    @property
    def remote(self) -> bool:
        """Runs at a vendor: prompts and reference files leave this machine (needs ``allow_remote``)."""
        return bool(self.extra.get("remote", False))


@dataclass(frozen=True)
class ComplianceConfig:
    enabled: bool = True
    implicit_metadata: bool = True
    explicit_label: str = "off"
    explicit_label_key: str = "compliance.label.aigc"
    require_voice_consent: bool = True
    require_likeness_consent: bool = True
    restricted_license: str = "alert"   # models with commercial_ok = false: block | alert | off


@dataclass(frozen=True)
class RecipeStep:
    kind: str
    model: str = ""  # empty => default model for the kind
    tier: str = ""  # empty => decided by the caller
    slot: str = "main"
    when: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Recipe:
    name: str
    label_key: str
    steps: tuple[RecipeStep, ...]


@dataclass(frozen=True)
class Pipeline:
    """One complete, chosen set of models and settings (see ``pipelines.toml``); a project uses exactly one."""

    name: str
    label_key: str
    note_key: str
    delivery_profile: str
    tier: str
    models: Mapping[str, str]
    requires: tuple[str, ...] = ()
    model_params: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    workflow: Mapping[str, Any] = field(default_factory=dict)
    edit: Mapping[str, Any] = field(default_factory=dict)
    mix: Mapping[str, Any] = field(default_factory=dict)
    rating: str = ""   # a content rating every project of this plan starts with ("" = the project's own choice)


@dataclass(frozen=True)
class Range:
    min: float
    default: float
    max: float

    def clamp_check(self, value: float) -> bool:
        return self.min <= value <= self.max


@dataclass(frozen=True)
class WorkKind:
    """A kind of work (drama series, advert, film ...): recommended plan, structure and the usual size."""

    name: str
    label_key: str
    note_key: str
    pipeline: str
    seasons: bool
    episodes: Range
    episode_sec: Range
    ask: tuple[str, ...]
    guidance: str = ""
    # how the writing agents write this kind of work (rhythm, structure, dialogue density) and the limits that follow
    # from it; shot_sec is also the range a planned shot's length is held to (see workflow.stages.shot_bounds)
    writing: str = ""
    dialogue_chars: int = 25
    shot_sec: Range = Range(2.0, 4.0, 6.0)


@dataclass(frozen=True)
class AuthRole:
    name: str
    write: bool = False
    create_project: bool = False
    admin: bool = False


@dataclass(frozen=True)
class AuthConfig:
    mode: str = "off"
    session_hours: int = 168
    min_password_length: int = 8
    login_max_failures: int = 5
    lockout_minutes: int = 10
    cookie_name: str = "sa_session"
    public_prefixes: tuple[str, ...] = ()
    signed_in_prefixes: tuple[str, ...] = ()
    admin_prefixes: tuple[str, ...] = ()
    project_prefixes: tuple[str, ...] = ()
    allow_registration: bool = True      # people can ask for an account on the sign-in page (an admin reviews the age)
    registration_role: str = "viewer"    # the role of a self-registered account until an admin changes it
    max_pending_registrations: int = 50  # age reviews waiting; more requests are refused until an admin catches up
    roles: Mapping[str, AuthRole] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        return self.mode == "token"


UPDATE_MODES = ("auto", "on", "off")


@dataclass(frozen=True)
class UpdateConfig:
    """``[update]`` in services.toml: the in-app "update and restart" (``storyagent.update``)."""

    enabled: str = "auto"          # auto = only on the production checkout, on = always, off = never
    remote: str = "origin"
    branch: str = "main"
    step_timeout_sec: float = 1800.0
    keep_logs: int = 20


@dataclass(frozen=True)
class LLMBackend:
    name: str
    kind: str
    url: str
    service: str = ""  # linked [services.<name>] when the URL comes from there
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LLMRole:
    name: str
    backend: str
    model: str
    params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Settings:
    home: Path
    config_dir: Path
    locale: str
    services: Mapping[str, ServiceConfig]
    tools: Mapping[str, Mapping[str, str]]
    models: Mapping[str, ModelSpec]
    default_models: Mapping[str, str]
    delivery: Mapping[str, Any]
    runtime: Mapping[str, Any]
    compliance: ComplianceConfig
    recipes: Mapping[str, Recipe]
    llm_backends: Mapping[str, LLMBackend]
    llm_roles: Mapping[str, LLMRole]
    healthcheck_required: tuple[str, ...]
    healthcheck_min_free_gib: float = 50.0
    legacy_db_path: Path | None = None
    api: Mapping[str, Any] = field(default_factory=dict)  # [api] host/port/cors_origins/sse_*
    workflow: Mapping[str, Any] = field(default_factory=dict)  # [workflow] produce/compose defaults
    launch: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)  # [launch.<service>] how to start it
    pipelines: Mapping[str, Pipeline] = field(default_factory=dict)
    default_pipeline: str = ""
    kinds: Mapping[str, WorkKind] = field(default_factory=dict)
    default_kind: str = ""
    genres: Genres = field(default_factory=Genres)          # genres.toml: craft notes per genre for the writers
    auth: AuthConfig = field(default_factory=AuthConfig)
    grammar: Grammar = field(default_factory=Grammar)     # grammar.toml: the shot grammar check
    wiki: WikiConfig = field(default_factory=WikiConfig)  # wiki.toml: where the wiki pages come from
    platforms: Platforms = field(default_factory=Platforms)     # platforms.toml: delivery presets per destination
    content: ContentConfig = field(default_factory=ContentConfig)   # content.toml: ratings, vault, unlock, hard gates
    setup: SetupConfig = field(default_factory=SetupConfig)         # setup.toml: the install guide's catalog
    update: UpdateConfig = field(default_factory=UpdateConfig)      # services.toml [update]: update and hot restart
    # llm.toml [llm.ratings.<rating>]: rating -> role ("*" = every role) -> the model that rating's projects use
    llm_ratings: Mapping[str, Mapping[str, LLMRole]] = field(default_factory=dict)

    # -- derived paths ----------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.home / "storyagent.db"

    @property
    def projects_dir(self) -> Path:
        return self.home / "projects"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def vault_dir(self) -> Path:
        return self.home / self.content.vault_dir

    def project_media_dir(self, project_slug: str, kind: str, shot_id: int | str | None = None,
                         rating: str | None = None) -> Path:
        """projects/<proj>/media/<kind>[/<shot_id>] — the single artifact root; a rating whose policy says ``vault``
        puts it under the vault instead (``<vault>/<proj>/media/...``)."""
        root = self.vault_dir if rating and self.content.policy(rating).vault else self.projects_dir
        base = root / project_slug / "media" / kind
        return base / str(shot_id) if shot_id is not None else base

    # -- lookups ----------------------------------------------------------
    def service(self, name: str) -> ServiceConfig:
        try:
            return self.services[name]
        except KeyError:
            raise ConfigError(f"unknown service: {name!r}") from None

    def tool_path(self, tool: str, key: str) -> Path | None:
        """Expanded path for ``[tools.<tool>] <key>``; ``None`` when unset/empty."""
        raw = self.tools.get(tool, {}).get(key, "")
        return Path(raw).expanduser() if raw else None

    def model(self, ref: str) -> ModelSpec:
        try:
            return self.models[ref]
        except KeyError:
            raise ConfigError(f"unknown model ref: {ref!r}") from None

    def default_model(self, kind: str) -> ModelSpec:
        try:
            return self.model(self.default_models[kind])
        except KeyError:
            raise ConfigError(f"no default model configured for kind {kind!r}") from None

    def recipe(self, name: str) -> Recipe:
        try:
            return self.recipes[name]
        except KeyError:
            raise ConfigError(f"unknown recipe: {name!r}") from None

    def pipeline(self, name: str = "") -> Pipeline:
        name = name or self.default_pipeline
        try:
            return self.pipelines[name]
        except KeyError:
            raise ConfigError(
                f"unknown pipeline: {name!r} (define it in pipelines.toml, or pick another plan)") from None

    def kind(self, name: str = "") -> WorkKind:
        name = name or self.default_kind
        try:
            return self.kinds[name]
        except KeyError:
            raise ConfigError(f"unknown kind of work: {name!r}") from None

    def for_pipeline(self, name: str = "", *, models: Mapping[str, str] | None = None,
                     workflow: Mapping[str, Any] | None = None) -> Settings:
        """The settings a project of this plan runs with: the plan's models replace the defaults of their kinds, its
        parameters/tiers are merged into those models, its workflow/edit/mix are merged over the global ones and its
        delivery profile is the default frame. ``models`` / ``workflow`` are the person's changes on top of the plan
        (see ``storyagent.pipelines``). Everything else is the global configuration."""
        plan = self.pipeline(name)
        chosen = dict(plan.models if models is None else models)
        models_by_ref = dict(self.models)
        for ref, over in plan.model_params.items():
            base = models_by_ref[ref]
            over = dict(over)
            tiers = {t: dict(v) for t, v in base.tiers.items()}
            for tier, values in dict(over.pop("tiers", {})).items():
                tiers[tier] = {**tiers.get(tier, {}), **values}
            models_by_ref[ref] = replace(base, params={**base.params, **over}, tiers=tiers)
        delivery = deep_merge(dict(self.delivery), {
            "default": {"profile": plan.delivery_profile}, "edit": dict(plan.edit), "mix": dict(plan.mix)})
        return replace(
            self, models=models_by_ref, default_models={**self.default_models, **chosen}, delivery=delivery,
            workflow=deep_merge(dict(self.workflow), {**plan.workflow, "tier": plan.tier, **dict(workflow or {})}),
            default_pipeline=plan.name)

    def llm_role(self, role: str) -> LLMRole:
        """Role routing with fallback to the ``default`` role."""
        return self.llm_roles.get(role) or self.llm_roles["default"]

    def llm_route(self, rating: str, role: str) -> LLMRole | None:
        """The model a rating sends ``role`` to (its own entry for the role, else the rating's ``*``), or ``None``."""
        routes = self.llm_ratings.get(rating or "")
        return (routes.get(role) or routes.get("*")) if routes else None

    @property
    def llm_unload_policy(self) -> str:
        return str(self.runtime["llm_unload_policy"])

    @property
    def strict_params(self) -> bool:
        return bool(self.runtime.get("strict_params", False))

    def delivery_profile(self, name: str | None = None) -> Mapping[str, Any]:
        profiles = self.delivery["profiles"]
        name = name or self.delivery["default"]["profile"]
        try:
            return profiles[name]
        except KeyError:
            raise ConfigError(f"unknown delivery profile: {name!r}") from None

    def compliance_for(self, project_settings: Mapping[str, Any] | None = None) -> ComplianceConfig:
        """Global config, overridden by ``projects.settings['compliance']``.

        The environment switch ``STORY_AGENT_COMPLIANCE`` was folded into the global value at load time;
        a project may still opt out/in explicitly (the project is the more specific scope).
        """
        override = (project_settings or {}).get("compliance")
        if not override:
            return self.compliance
        known = {f for f in ComplianceConfig.__dataclass_fields__}
        unknown = set(override) - known
        if unknown:
            raise ConfigError(f"unknown project compliance keys: {sorted(unknown)}")
        merged = {**self.compliance.__dict__, **override}
        return _build_compliance(merged)


# ---------------------------------------------------------------------------
def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_home() -> Path:
    """<repo>/data when running from a checkout, else ~/.storyagent."""
    root = _repo_root()
    if (root / "pyproject.toml").exists():
        return root / "data"
    return Path.home() / ".storyagent"


def _read_default(name: str) -> dict[str, Any]:
    text = resources.files("storyagent.config").joinpath("defaults", f"{name}.toml").read_text("utf-8")
    return tomllib.loads(text)


def _read_override(config_dir: Path, name: str) -> dict[str, Any]:
    path = config_dir / f"{name}.toml"
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text("utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc


def deep_merge(base: dict[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


_MODEL_KNOWN = {
    "kind", "provider", "version", "family", "heavy", "est_memory_gib", "license_tag",
    "commercial_ok", "attribution", "prompt_profile", "prompt_language", "timeout_sec", "params", "tiers",
}
# Dialects written for English-only models; ``prompt_language`` in models.toml overrides this default.
ENGLISH_PROFILES = frozenset({"natural_en", "cinematic_en", "ltx_av", "h3_structured"})


def _build_models(raw: Mapping[str, Any]) -> dict[str, ModelSpec]:
    out: dict[str, ModelSpec] = {}
    for ref, spec in raw.get("models", {}).items():
        for required in ("kind", "provider"):
            if required not in spec:
                raise ConfigError(f"model {ref!r} is missing {required!r}")
        if spec["kind"] not in _VALID_KINDS:
            raise ConfigError(f"model {ref!r}: unknown kind {spec['kind']!r}")
        tiers = spec.get("tiers", {})
        bad_tiers = set(tiers) - _VALID_TIERS
        if bad_tiers:
            raise ConfigError(f"model {ref!r}: unknown tiers {sorted(bad_tiers)}")
        out[ref] = ModelSpec(
            ref=ref,
            kind=spec["kind"],
            provider=spec["provider"],
            version=str(spec.get("version", "")),
            family=str(spec.get("family", ref)),
            heavy=bool(spec.get("heavy", False)),
            est_memory_gib=float(spec.get("est_memory_gib", 0.0)),
            license_tag=str(spec.get("license_tag", "")),
            commercial_ok=bool(spec.get("commercial_ok", True)),
            attribution=str(spec.get("attribution", "")),
            prompt_profile=str(spec.get("prompt_profile", "plain")),
            prompt_language=str(spec.get("prompt_language", "en" if spec.get("prompt_profile") in ENGLISH_PROFILES
                                         else "")),
            timeout_sec=int(spec.get("timeout_sec", 3600)),
            params=dict(spec.get("params", {})),
            tiers={t: dict(v) for t, v in tiers.items()},
            extra={k: v for k, v in spec.items() if k not in _MODEL_KNOWN},
        )
    return out


def _build_auth(raw: Mapping[str, Any], mode_override: str | None) -> AuthConfig:
    a = dict(raw.get("auth", {}))
    mode = (mode_override or str(a.get("mode", "off"))).strip().lower()
    if mode not in AUTH_MODES:
        raise ConfigError(f"auth.mode must be one of {AUTH_MODES}, got {mode!r}")
    roles = {name: AuthRole(name, bool(v.get("write", False)), bool(v.get("create_project", False)),
                            bool(v.get("admin", False)))
             for name, v in dict(a.get("roles", {})).items()}
    if not any(r.admin for r in roles.values()):
        raise ConfigError("auth.roles: at least one role needs admin = true")
    if str(a.get("registration_role", "viewer")) not in roles:
        raise ConfigError("auth.registration_role names no role in [auth.roles]")
    return AuthConfig(
        mode=mode, session_hours=int(a.get("session_hours", 168)),
        min_password_length=int(a.get("min_password_length", 8)),
        login_max_failures=int(a.get("login_max_failures", 5)),
        lockout_minutes=int(a.get("lockout_minutes", 10)), cookie_name=str(a.get("cookie_name", "sa_session")),
        public_prefixes=tuple(a.get("public_prefixes", ())),
        signed_in_prefixes=tuple(a.get("signed_in_prefixes", ())), admin_prefixes=tuple(a.get("admin_prefixes", ())),
        project_prefixes=tuple(a.get("project_prefixes", ())), roles=roles,
        allow_registration=bool(a.get("allow_registration", True)),
        registration_role=str(a.get("registration_role", "viewer")),
        max_pending_registrations=int(a.get("max_pending_registrations", 50)),
    )


def _build_update(raw: Mapping[str, Any]) -> UpdateConfig:
    value = raw.get("enabled", "auto")
    mode = "on" if value is True else "off" if value is False else str(value).strip().lower()
    if mode not in UPDATE_MODES:
        raise ConfigError(f"[update] enabled must be true, false or \"auto\", got {value!r}")
    remote, branch = str(raw.get("remote", "origin")).strip(), str(raw.get("branch", "main")).strip()
    if not remote or not branch or remote.startswith("-") or branch.startswith("-"):
        raise ConfigError("[update] remote and branch must be names (not empty, not starting with '-')")
    timeout, keep = float(raw.get("step_timeout_sec", 1800)), int(raw.get("keep_logs", 20))
    if timeout <= 0 or keep < 1:
        raise ConfigError("[update] step_timeout_sec and keep_logs must be positive")
    return UpdateConfig(enabled=mode, remote=remote, branch=branch, step_timeout_sec=timeout, keep_logs=keep)


LICENSE_MODES = ("block", "alert", "off")


def _restricted_license_mode(raw: Mapping[str, Any]) -> str:
    """``restricted_license``; the older ``require_restricted_license_ack`` (true = block, false = off) still reads."""
    if "restricted_license" in raw:
        mode = str(raw["restricted_license"])
    elif "require_restricted_license_ack" in raw:
        mode = "block" if raw["require_restricted_license_ack"] else "off"
    else:
        mode = "alert"
    if mode not in LICENSE_MODES:
        raise ConfigError(f"compliance.restricted_license must be one of {LICENSE_MODES}, got {mode!r}")
    return mode


def _build_compliance(raw: Mapping[str, Any]) -> ComplianceConfig:
    cfg = ComplianceConfig(
        enabled=bool(raw.get("enabled", True)),
        implicit_metadata=bool(raw.get("implicit_metadata", True)),
        explicit_label=str(raw.get("explicit_label", "off")),
        explicit_label_key=str(raw.get("explicit_label_key", "compliance.label.aigc")),
        require_voice_consent=bool(raw.get("require_voice_consent", True)),
        require_likeness_consent=bool(raw.get("require_likeness_consent", True)),
        restricted_license=_restricted_license_mode(raw),
    )
    if cfg.explicit_label not in EXPLICIT_LABEL_MODES:
        raise ConfigError(f"compliance.explicit_label must be one of {EXPLICIT_LABEL_MODES}")
    return cfg


def _parse_switch(name: str, value: str) -> bool:
    v = value.strip().lower()
    if v in _TRUE:
        return True
    if v in _FALSE:
        return False
    raise ConfigError(f"{name} must be on/off (got {value!r})")


def _build_recipes(
    raw: Mapping[str, Any], models: Mapping[str, ModelSpec], defaults: Mapping[str, str]
) -> dict[str, Recipe]:
    out: dict[str, Recipe] = {}
    for name, spec in raw.get("recipes", {}).items():
        steps: list[RecipeStep] = []
        for i, st in enumerate(spec.get("steps", [])):
            where = f"recipe {name!r} step {i + 1}"
            kind = st.get("kind", "")
            if kind not in _VALID_KINDS:
                raise ConfigError(f"{where}: unknown kind {kind!r}")
            model = st.get("model", "")
            if model:
                if model not in models:
                    raise ConfigError(f"{where}: unknown model {model!r}")
                if models[model].kind != kind:
                    raise ConfigError(f"{where}: model {model!r} is {models[model].kind!r}, not {kind!r}")
            elif kind not in defaults:
                raise ConfigError(f"{where}: no model given and no default model for {kind!r}")
            tier = st.get("tier", "")
            if tier and tier not in _VALID_TIERS:
                raise ConfigError(f"{where}: unknown tier {tier!r}")
            steps.append(
                RecipeStep(kind, model, tier, st.get("slot", "main"), st.get("when", ""), dict(st.get("params", {})))
            )
        if not steps:
            raise ConfigError(f"recipe {name!r} has no steps")
        out[name] = Recipe(name, spec.get("label_key", f"recipe.{name}"), tuple(steps))
    return out


def _num(where: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"{where} must be a number")
    return float(value)


def _build_range(where: str, raw: Mapping[str, Any]) -> Range:
    lo, default, hi = (_num(f"{where}.{k}", raw.get(k)) for k in ("min", "default", "max"))
    if not 0 < lo <= default <= hi:
        raise ConfigError(f"{where}: needs 0 < min <= default <= max")
    return Range(lo, default, hi)


def _build_pipelines(
    raw: Mapping[str, Any], models: Mapping[str, ModelSpec], delivery: Mapping[str, Any], known: set[str],
) -> dict[str, Pipeline]:
    out: dict[str, Pipeline] = {}
    for name, spec in raw.get("pipelines", {}).items():
        where = f"pipeline {name!r}"
        profile = str(spec.get("delivery_profile", ""))
        if profile not in delivery["profiles"]:
            raise ConfigError(f"{where}: unknown delivery profile {profile!r}")
        tier = str(spec.get("tier", "preview"))
        if tier not in _VALID_TIERS:
            raise ConfigError(f"{where}: unknown tier {tier!r}")
        plan_models = dict(spec.get("models", {}))
        for kind, ref in plan_models.items():
            if kind not in _VALID_KINDS:
                raise ConfigError(f"{where}: unknown media kind {kind!r}")
            if ref not in models:
                raise ConfigError(f"{where}: {kind} -> unknown model {ref!r}")
            if models[ref].kind != kind:
                raise ConfigError(f"{where}: {kind} -> {ref!r} is a {models[ref].kind!r} model")
        missing = [k for k in CORE_KINDS if k not in plan_models]
        if missing:
            raise ConfigError(f"{where}: models missing for {missing}")
        params = {ref: dict(v) for ref, v in dict(spec.get("model_params", {})).items()}
        for ref, over in params.items():
            if ref not in models:
                raise ConfigError(f"{where}: model_params for unknown model {ref!r}")
            if set(over.get("tiers", {})) - _VALID_TIERS:
                raise ConfigError(f"{where}: model_params.{ref} has unknown tiers")
        requires = tuple(spec.get("requires", ()))
        unknown = [r for r in requires if r not in known]
        if unknown:
            raise ConfigError(f"{where}: requires lists unknown entries {unknown}")
        out[name] = Pipeline(
            name=name, label_key=str(spec.get("label_key", f"pipeline.{name}")),
            note_key=str(spec.get("note_key", "")), delivery_profile=profile, tier=tier, models=plan_models,
            requires=requires, model_params=params, workflow=dict(spec.get("workflow", {})),
            edit=dict(spec.get("edit", {})), mix=dict(spec.get("mix", {})), rating=str(spec.get("rating", "")),
        )
    return out


def _build_kinds(raw: Mapping[str, Any], pipelines: Mapping[str, Pipeline]) -> dict[str, WorkKind]:
    out: dict[str, WorkKind] = {}
    for name, spec in raw.get("kinds", {}).items():
        where = f"kind {name!r}"
        if spec.get("pipeline") not in pipelines:
            raise ConfigError(f"{where}: unknown pipeline {spec.get('pipeline')!r}")
        ask = tuple(spec.get("ask", ()))
        bad = [a for a in ask if a not in BRIEF_QUESTIONS]
        if bad:
            raise ConfigError(f"{where}: ask lists unknown questions {bad}; allowed: {list(BRIEF_QUESTIONS)}")
        episodes = _build_range(f"{where}.episodes", spec.get("episodes", {}))
        out[name] = WorkKind(
            name=name, label_key=str(spec.get("label_key", f"brief.kind.{name}")),
            note_key=str(spec.get("note_key", "")),
            pipeline=str(spec["pipeline"]), seasons=bool(spec.get("seasons", False)), episodes=episodes,
            episode_sec=_build_range(f"{where}.episode_sec", spec.get("episode_sec", {})), ask=ask,
            guidance=str(spec.get("guidance", "")), writing=str(spec.get("writing", "")),
            dialogue_chars=_dialogue_chars(where, spec.get("dialogue_chars", 25)),
            shot_sec=(_build_range(f"{where}.shot_sec", spec["shot_sec"]) if "shot_sec" in spec
                      else Range(2.0, 4.0, 6.0)),
        )
    return out


def _dialogue_chars(where: str, raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 4:
        raise ConfigError(f"{where}: dialogue_chars must be a whole number of at least 4")
    return raw


def _build_llm(
    raw: Mapping[str, Any], services: Mapping[str, ServiceConfig]
) -> tuple[dict[str, LLMBackend], dict[str, LLMRole], dict[str, dict[str, LLMRole]]]:
    backends: dict[str, LLMBackend] = {}
    for name, spec in raw.get("llm", {}).get("backends", {}).items():
        kind = spec.get("kind", "")
        if kind not in LLM_BACKEND_KINDS:
            raise ConfigError(f"llm backend {name!r}: kind must be one of {LLM_BACKEND_KINDS}")
        service = spec.get("service", "")
        if service:
            if service not in services:
                raise ConfigError(f"llm backend {name!r}: unknown service {service!r}")
            url = services[service].url
        else:
            url = str(spec.get("url", "")).rstrip("/")
            if not url:
                raise ConfigError(f"llm backend {name!r}: needs `service` or `url`")
        options = {k: v for k, v in spec.items() if k not in ("kind", "service", "url")}
        declared = options.get("configured_models", [])
        if not isinstance(declared, list) or any(not isinstance(m, str) or not m.strip() for m in declared):
            raise ConfigError(f"llm backend {name!r}: configured_models must be a list of non-empty model IDs")
        if not isinstance(options.get("chat_template_kwargs", {}), dict):
            raise ConfigError(f"llm backend {name!r}: chat_template_kwargs must be a table")
        backends[name] = LLMBackend(name, kind, url, service, options)
    roles: dict[str, LLMRole] = {}
    for name, spec in raw.get("llm", {}).get("roles", {}).items():
        if spec.get("backend") not in backends:
            raise ConfigError(f"llm role {name!r}: unknown backend {spec.get('backend')!r}")
        if not spec.get("model"):
            raise ConfigError(f"llm role {name!r}: model is required")
        roles[name] = LLMRole(name, spec["backend"], spec["model"], dict(spec.get("params", {})))
    if "default" not in roles:
        raise ConfigError("llm.roles.default is required")
    return backends, roles, _build_llm_ratings(raw.get("llm", {}).get("ratings", {}), backends)


def _build_llm_ratings(raw: Mapping[str, Any], backends: Mapping[str, LLMBackend]) -> dict[str, dict[str, LLMRole]]:
    """``[llm.ratings.X]`` with ``backend`` + ``model`` (every role) and/or ``[llm.ratings.X.roles.R]`` (one role)."""
    out: dict[str, dict[str, LLMRole]] = {}
    for rating, spec in raw.items():
        routes: dict[str, LLMRole] = {}
        entries = ([("*", spec)] if "model" in spec or "backend" in spec else []) + list(spec.get("roles", {}).items())
        for role, entry in entries:
            if entry.get("backend") not in backends:
                raise ConfigError(f"llm.ratings.{rating} {role!r}: unknown backend {entry.get('backend')!r}")
            if not entry.get("model"):
                raise ConfigError(f"llm.ratings.{rating} {role!r}: model is required")
            routes[role] = LLMRole(role, entry["backend"], entry["model"], dict(entry.get("params", {})))
        out[rating] = routes
    return out


def _build_api(raw: Mapping[str, Any]) -> dict[str, Any]:
    api = {"host": "", "port": 0, "cors_origins": [], "sse_poll_seconds": 0.5, "sse_keepalive_seconds": 15,
           "max_upload_mb": 2048, **raw}
    if not isinstance(api["port"], int) or not 0 < api["port"] < 65536:
        raise ConfigError(f"[api] port must be 1..65535, got {api['port']!r}")
    if not api["host"]:
        raise ConfigError("[api] host is required")
    if not isinstance(api["cors_origins"], list):
        raise ConfigError("[api] cors_origins must be a list")
    return api


def _build_launch(raw: Mapping[str, Any], services: Mapping[str, ServiceConfig]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name, spec in raw.items():
        if name not in services:
            raise ConfigError(f"[launch.{name}] names no service in [services]")
        argv = spec.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
            raise ConfigError(f"[launch.{name}] argv must be a non-empty list of strings")
        env = spec.get("env", {})
        if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
            raise ConfigError(f"[launch.{name}] env must be a table of strings")
        out[name] = {
            "argv": list(argv), "cwd": str(spec.get("cwd", "")), "env": dict(env),
            "bulk": bool(spec.get("bulk", True)), "launcher": bool(spec.get("launcher", False)),
            "timeout_sec": float(spec.get("timeout_sec", 120)), "hint_key": str(spec.get("hint_key", "")),
            "stop": str(spec.get("stop", "")), "auto_start": bool(spec.get("auto_start", False)),
        }
        if out[name]["stop"] not in ("", "port"):
            raise ConfigError(f"[launch.{name}] stop must be \"\" (not stoppable from here) or \"port\"")
    return out


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env

    home = Path(env[ENV_HOME]).expanduser() if env.get(ENV_HOME) else default_home()
    config_dir = (
        Path(env[ENV_CONFIG_DIR]).expanduser() if env.get(ENV_CONFIG_DIR) else home / "config"
    )

    overrides = {name: _read_override(config_dir, name) for name in _CONFIG_FILES}
    merged = {name: deep_merge(_read_default(name), overrides[name]) for name in _CONFIG_FILES}

    services: dict[str, ServiceConfig] = {}
    for name, spec in merged["services"].get("services", {}).items():
        url = env.get(f"STORY_AGENT_{name.upper()}_URL") or spec["url"]
        local = overrides["services"].get("services", {}).get(name, {})
        pinned = env.get(f"STORY_AGENT_{name.upper()}_URL") or ("url" in local and "discovery_dir" not in local)
        services[name] = ServiceConfig(
            name=name,
            url=url.rstrip("/"),
            health_path=spec.get("health_path", "/"),
            probe_only=bool(spec.get("probe_only", False)),
            enabled=bool(spec.get("enabled", True)),
            discovery_dir="" if pinned else str(spec.get("discovery_dir", "")),
        )

    models_raw = merged["models"]
    models = _build_models(models_raw)
    defaults = dict(models_raw.get("defaults", {}))
    for kind, ref in defaults.items():
        if kind not in _VALID_KINDS:
            raise ConfigError(f"[defaults] unknown media kind {kind!r}")
        if ref not in models:
            raise ConfigError(f"[defaults] {kind} -> unknown model ref {ref!r}")
        if models[ref].kind != kind:
            raise ConfigError(f"[defaults] {kind} -> {ref!r} is a {models[ref].kind!r} model")

    runtime = dict(merged["services"].get("runtime", {}))
    if env.get(ENV_UNLOAD):
        runtime["llm_unload_policy"] = env[ENV_UNLOAD]
    if runtime.get("llm_unload_policy") not in UNLOAD_POLICIES:
        raise ConfigError(
            f"llm_unload_policy must be one of {UNLOAD_POLICIES}, got {runtime.get('llm_unload_policy')!r}"
        )

    delivery = merged["delivery"]
    if delivery["default"]["profile"] not in delivery["profiles"]:
        raise ConfigError(f"default delivery profile {delivery['default']['profile']!r} not defined")

    compliance_raw = dict(merged["compliance"].get("compliance", {}))
    if env.get(ENV_COMPLIANCE):
        compliance_raw["enabled"] = _parse_switch(ENV_COMPLIANCE, env[ENV_COMPLIANCE])
    compliance = _build_compliance(compliance_raw)

    tools_cfg = merged["services"].get("tools", {})
    health_cfg = merged["services"].get("healthcheck", {})
    required = tuple(health_cfg.get("required", ()))
    known_entries = set(services) | {f"tool.{t}" for t in tools_cfg}
    unknown_required = [r for r in required if r not in known_entries]
    if unknown_required:
        raise ConfigError(f"[healthcheck] required lists unknown entries: {unknown_required}")

    pipelines = _build_pipelines(merged["pipelines"], models, delivery, known_entries)
    default_pipeline = str(merged["pipelines"].get("default", {}).get("pipeline", ""))
    if default_pipeline not in pipelines:
        raise ConfigError(f"[default] pipeline {default_pipeline!r} is not defined in pipelines.toml")
    kinds = _build_kinds(merged["kinds"], pipelines)
    default_kind = str(merged["kinds"].get("default", {}).get("kind", ""))
    if default_kind not in kinds:
        raise ConfigError(f"[default] kind {default_kind!r} is not defined in kinds.toml")
    content = build_content(merged["content"], ConfigError)
    for ref, model in models.items():
        rating = model.extra.get("rating")
        if rating is not None and not content.known(str(rating)):
            raise ConfigError(f"model {ref!r}: unknown rating {rating!r}; known: {sorted(content.ratings)}")
    for name, plan in pipelines.items():
        if plan.rating and not content.known(plan.rating):
            raise ConfigError(f"pipeline {name!r}: unknown rating {plan.rating!r}; known: {sorted(content.ratings)}")
    backends, roles, llm_ratings = _build_llm(merged["llm"], services)
    for rating in llm_ratings:
        if not content.known(rating):
            raise ConfigError(f"llm.ratings.{rating}: unknown rating; known: {sorted(content.ratings)}")
    launch = _build_launch(merged["services"].get("launch", {}), services)
    legacy = env.get(ENV_LEGACY_DB)
    return Settings(
        home=home,
        config_dir=config_dir,
        locale=env.get(ENV_LOCALE) or DEFAULT_LOCALE,
        services=services,
        tools={k: dict(v) for k, v in merged["services"].get("tools", {}).items()},
        models=models,
        default_models=defaults,
        delivery=delivery,
        runtime=runtime,
        compliance=compliance,
        recipes=_build_recipes(merged["recipes"], models, defaults),
        llm_backends=backends,
        llm_roles=roles,
        llm_ratings=llm_ratings,
        healthcheck_required=required,
        healthcheck_min_free_gib=float(health_cfg.get("min_free_gib", 50)),
        legacy_db_path=Path(legacy).expanduser() if legacy else None,
        api=_build_api(merged["services"].get("api", {})),
        workflow=dict(merged["services"].get("workflow", {})),
        launch=launch,
        pipelines=pipelines,
        default_pipeline=default_pipeline,
        kinds=kinds,
        default_kind=default_kind,
        genres=build_genres(merged["genres"], ConfigError),
        auth=_build_auth(merged["auth"], env.get(ENV_AUTH)),
        grammar=build_grammar(merged["grammar"], ConfigError),
        wiki=build_wiki(merged["wiki"], ConfigError),
        platforms=build_platforms(merged["platforms"], ConfigError),
        content=content,
        setup=build_setup(merged["setup"], ConfigError),
        update=_build_update(merged["services"].get("update", {})),
    )


_cached: Settings | None = None


def get_settings(reload: bool = False) -> Settings:
    """Process-wide settings (env is read once; tests pass ``reload=True``)."""
    global _cached
    if _cached is None or reload:
        _cached = load_settings()
    return _cached
