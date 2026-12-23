# Configuration

Nothing is hard-wired: pipelines differ, so defaults are layered and every layer is optional.

## Layers (low -> high)

1. Packaged defaults `storyagent/config/defaults/*.toml`
2. `$STORY_AGENT_HOME/config/*.toml` (same file names; tables are deep-merged, so you only write what you change)
3. Environment variables
4. Project settings (`projects.settings` JSON)
5. Per job / per spec `params`

`$STORY_AGENT_HOME` defaults to `<repo>/data`. Inspect the result with `storyagent config show`.

## Files

| File | Purpose |
|---|---|
| `platforms.toml` | delivery presets per destination: frame, fps, reframe (crop/pad/blur), loudnorm I/TP/LRA, crf or `max_mb`, `max_duration_sec`, cover/teaser seconds (`docs/API.md` "Delivery per platform"); the packaged numbers are common conventions, not any service's rules |
| `content.toml` | content ratings (`[content.ratings.<name>]`: rank, mask_ui, vault, log_prompts, allow_export, allow_remote, gates), `vault_dir`, `volume_mount`, `unlock_ttl_sec`, hard gates (`min_adult_age`, `blocked_terms`); a model may carry `rating = "restricted"` in `models.toml` (`docs/RESTRICTED_CONTENT.md`) |
| `grammar.toml` | the shot grammar check: framing scale and per-rule severity/thresholds (`docs/API.md` "Shot grammar") |
| `services.toml` | `[services.<name>]` url/health_path/enabled/probe_only (acestep 8001, drawthings 7860 (Draw Things' API Server; the `drawthings` provider), comfy 8188 (Stable Audio 3 sound effects), ollama, phosphene 8198, llamacpp (off)); `[tools.<name>]` binaries and model dirs (h3, h3image, cosyvoice, lora_train, mflux, whisper, seedvc, ffmpeg); `[runtime]` worker knobs (incl. `pack_max_gib`, `loose_rules`: file-name rules for `pack import-folder`); `[healthcheck]` required + min_free_gib; `[update]` the in-app update and hot restart: `enabled` (`"auto"` default = only on the production checkout - the main work tree, on `branch`; `true` = any checkout; `false` = never), `remote` (`origin`), `branch` (`main`), `step_timeout_sec` (1800: a step that takes longer is stopped and fails), `keep_logs` (20 update logs in `<home>/logs/`). Needs `git`, `uv`, `pnpm` on the PATH of the process that runs `storyagent serve`. See RUNBOOK "生产部署与更新" |
| `auth.toml` | `[auth]` `mode` (off/token, env `STORY_AGENT_AUTH`), `session_hours`, `min_password_length`, `login_max_failures`, `lockout_minutes`, `cookie_name`, `allow_registration` / `registration_role` / `max_pending_registrations` (self-registration on the sign-in page; the account starts as that role with an unapproved age), `public_prefixes` / `signed_in_prefixes` / `admin_prefixes` / `project_prefixes` (which API paths are open, any-signed-in, admin-only, project create/delete); `[auth.roles.<name>]` flags `write`, `create_project`, `admin` (add your own roles) |
| `models.toml` | `[models.<ref>]`: kind, provider, family, version, heavy, est_memory_gib, `est_seconds` (seconds per job assumed by the estimate/plan until the ledger has history for the model; else the kind's figure), `max_refs` / `used_refs` (how many reference images the model takes: more than `max_refs` is refused, only `used_refs` are read; say it here for a ComfyUI workflow or a `cli` / `http` connector, whose adapter cannot know; the readiness check reads it, see `docs/WORKFLOW.md` "Readiness"), license_tag, commercial_ok, attribution, prompt_profile, `prompt_language` (`"en"` = the model reads English prompts only; default `"en"` for the English dialects `natural_en`/`cinematic_en`/`ltx_av`/`h3_structured`, else any language: the spec editor then offers a one-click "translate to English and preview" for a Chinese prompt, and a job queued with Chinese in it gets a `prompt_language` warning event — it still runs), timeout_sec, `params`, `tiers.draft/preview/final`, extra (e.g. `train_template`); `[defaults]` kind -> default model |
| `recipes.toml` | `[recipes.<name>]` ordered `[[steps]]` (kind, model, tier, slot, params, when). Validated at load and listed in `/api/meta`; the workflow does **not** execute them (`produce` derives its steps from the specs). Kept for compatibility; the unit that is chosen and enforced is the pipeline plan |
| `setup.toml` | The new-machine install guide's catalog (`docs/INSTALL.md`): `[machine]` (arch, macOS, disk margin, memory budget share, app folders), `[capabilities.X]` (`needs`, `rec_ram_gib`, `min_ram_gib`), `[profiles.X]` (`required` / `recommended`), `[components.X]` (`capability`, `size_gib`, `license`, `health`, `after`, `layout`, `[[detect]]` checks, `[[steps]]` command / download / manual). Add your own components under `$STORY_AGENT_HOME/config/setup.toml` |
| `wiki.toml` | The in-system wiki: `[wiki] docs` (the repository's `docs/` as a source) and `[[wiki.sources]]` (`name`, `path`, `include` allow-list, `exclude`, `restricted`, `rating`) for your own notes, e.g. an Obsidian vault. Only notes the include list names are read. See [WIKI.md](WIKI.md) |
| `pipelines.toml` | **Pipeline plans**: `[pipelines.<name>]` = one complete set for a project: `delivery_profile` (frame + length range), `tier`, `requires` (services/tools for the per-plan healthcheck), `[models]` (kind -> model; image.generate, video.generate, audio.tts, audio.music and compose.assemble are required), `[model_params."<ref>"]` (parameter/tier overrides within the plan), `[workflow]` / `[edit]` / `[mix]` (merged over the global ones). `[default] pipeline` = the plan of a new project. Optional `rating = "<rating>"`: projects of the plan start with at least that content rating (a restricted plan; example in `docs/examples/drawthings-lustify/`). Shipped: `vertical_drama`, `landscape_drama`, `tv_series`, `advert`, `feature_film`. A plan that does not hold together (missing core model, unknown model, wrong kind, unknown profile/tier/requires) is refused at load with the reason |
| `kinds.toml` | **Kinds of work** (extensible): `[kinds.<name>]` = recommended `pipeline`, `seasons` (true/false), `[episodes]` and `[episode_sec]` (`min`/`default`/`max`), `ask` (what the creation wizard asks: `seasons`, `episodes`, `episode_sec`, `audience`, `platform`), `guidance` (English paragraph for the story analysis), `writing` (English paragraph for every writing agent: pace and structure of the form), `dialogue_chars` (longest spoken line) and `[shot_sec]` (`min`/`default`/`max` shot length; also the range the shot plan holds shots to). Shipped: `drama_series`, `drama_single`, `tv_series`, `advert`, `feature_film`, `custom`. Add or change them under `$STORY_AGENT_HOME/config/kinds.toml`. See [WRITING.md](WRITING.md) |
| `genres.toml` | **Genre craft notes** for the writing agents: `[genres.<name>]` = `aliases` (words, any language, that select it from a project's genre text) and `guidance` (English craft note); `[default] max_matches` (2). Shipped: romance, mystery, thriller, historical, comedy, workplace, campus, scifi_fantasy, family, revenge, horror. Add or change them under `$STORY_AGENT_HOME/config/genres.toml`. See [WRITING.md](WRITING.md) |
| `compliance.toml` | `enabled`, `implicit_metadata`, `explicit_label` (`off|overlay|both`), `require_voice_consent`, `require_likeness_consent`, `restricted_license` (`alert` default: a model with a commercial-use limit runs, the screens show a notice until dismissed and the job log gets a `license_notice` event; `block`: refused unless the project sets `allow_restricted_licenses`; `off`; the older `require_restricted_license_ack` true/false still reads as block/off) |
| `llm.toml` | `[llm.backends.*]` (`ollama`, `llamacpp`, `openai_compat`; url comes from a service or `url`) and `[llm.roles.*]` (backend + model + params per agent role, `default` is the fallback; roles: default director character scene writer reviewer prompter sound composer translator knowledge). The model of a role can also be chosen on the language-model screen (web 「语言模型」, `GET/PUT/DELETE /api/llm...`, `storyagent llm roles|set|unset [--project N]`): stored in the database (`llm_overrides`, migration 019), global or per project (project wins), applied to the next call without a restart; `llm.toml` stays the fallback. `[llm.ratings.<rating>]` (`backend` + `model` for every role, `[llm.ratings.<rating>.roles.<role>]` for one) routes the projects of a content rating to their own model; a rating with `allow_remote = false` is refused any backend that is not on this computer (loopback address, or `local = true/false` in the backend's table). Order of choice: call > project choice on the screen > rating route > global choice > `[llm.roles.*]` |
| `delivery.toml` | Delivery profiles (`[profiles.*]`: size, fps, codec, episode length range), `[mix]` (gains, loudnorm, slow-down limit), `[edit]` (scene fade, recap / title / next cards and their lengths; per project in `settings.edit`), `[subtitles]` (font, size, colours as RRGGBB, bold, `border_style` 1 outline / 3 box, `alignment`), `[qc]` thresholds, `[estimate]` (assumptions of the size estimate: lines and effects per shot, portraits per work, locations per season) |

`services.toml` also holds `[launch.<service>]` (how the launch screen / `storyagent ops launch [--all|NAME]` starts that service: `argv` list without a shell, `cwd`, `env`, `bulk`, `launcher`, `timeout_sec`, `hint_key`, `stop` (`"port"` = a Stop button / `ops stop NAME` may end the same-user process listening on the service's port; default empty = never; packaged: ACE-Step); only listed services get a Start button; the packaged defaults start ollama, ACE-Step (`.venv/bin/python3 -m acestep.api_server` in `~/ACE-Step-1.5`) and open the Pinokio app for Phosphene) and `[workflow]` (`video_share` (fraction of an episode's shots that get a video clip, default 0.2), `video_min_per_episode` (2), `video_budget_hours` (0 = no limit; clips in the whole series) - each overridable per project in `projects.settings` and per shot with `shots.treatment`; `keyframe_from_references` (shot keyframes are composed with `image.edit` from the made portraits and scene image; false = text-to-image only; measured ~11 min per keyframe against ~1.5 min for text-to-image, and the production plan shows that cost; each location can override it with `scenes.keyframe_mode` = `auto` (this default) / `compose` / `text`, edited in the Story tab), `tier`, `default_voice`, `poll_seconds`, `takes`; story coherence: `outline_review_rounds` (how often an outline with holes goes back to the writer, default 2; 0 = read and report), `script_review_rounds` (1) and `script_review_max_scenes` (4) for the reading of the written script, `script_review_apply` (`confirm`: the reader's rewrites wait to be read and confirmed; `auto`: applied at once and kept so they can be taken back; a run to the film is always `auto`), see `docs/WORKFLOW.md` "Story coherence"; `preflight` (true: a run is looked at before it is queued and refused with the list of what is missing, see `docs/WORKFLOW.md` "Readiness")) and `[api]` for `storyagent serve`: `host`, `port`, `cors_origins` (browser origins allowed to call it; the Vite dev server by default), `sse_poll_seconds`, `sse_keepalive_seconds`, `max_upload_mb` (largest accepted upload, default 2048), `web_dir` (built web client; empty = `web/dist`). See [API.md](API.md).

**One plan per project.** A project is created with a kind of work, a pipeline plan and a brief (`POST /api/projects {kind, pipeline, brief{seasons, episodes_per_season, episode_sec, audience, platform}}`, `project create --kind --pipeline --seasons --episodes --episode-sec`, the web wizard); `POST /api/projects/estimate` / `project estimate` size it first (tasks per kind, models, machine time - measured times from the ledger where they exist, marked `~` otherwise). The plan is stored in `projects.pipeline` and decides, for every job, spec, workflow stage, production plan and series board of that project, the model of each task kind, the plan's parameter/tier overrides, the workflow/edit/mix options and the default frame (`Settings.for_pipeline`; `Ledger.settings_for(project_id)`). There is no per-project switch of a single model: to change a model, copy the plan under a new name and edit it. Changing the plan of a project (`PATCH /api/projects/{id} {pipeline}`, `project update --pipeline`) changes all of it at once, sets the frame to the new plan's (same direction only once pictures exist) and marks every asset that was made by a model the new plan does not use as **outdated** (`up_to_date(..., settings)`; imported files are never judged by model). A project without a plan (made before plans existed) keeps running on the global configuration. `GET /api/health?pipeline=` / `media healthcheck --pipeline|--project` treat what the plan `requires` as the required part.

**One direction per project.** The picture frame (vertical, landscape, square) is the project's delivery profile (`delivery.toml [profiles.*]` width x height), chosen when the project is created (`POST /api/projects` / `from-text` `delivery_profile`, `project create --profile`, the web form) and the aspect ratio follows from it. Every picture and video size is then derived from it: the picture/video models list a size once (`models.toml`, pixel budget per tier) and the ledger turns it to the project's shape (`media/params.py orient_size`: same pixel count, 16 px grid for pictures, 32 px for video; a model entry with `size_multiple = 64` sets its own grid, e.g. Draw Things); explicit `projects.settings.models.<ref>` / job sizes still win. Switching between vertical and landscape is refused once the project has pictures (`409`); a frame of the same direction (720p -> 1080p) may still change. Differences between clips are handled in the edit (compose crops/pads), not by mixing directions at generation.

**Memory and the queue.** Before a job starts the machine as a whole must have its memory free plus `[runtime] memory_headroom_gib` (default 8): the free + inactive + speculative + purgeable pages from `vm_stat`, so the operator's other apps count (`check_system_memory = false` turns it off; macOS only). If not, the job waits with reason `system_memory` instead of pushing the system into swap. `[runtime] max_concurrent_jobs = 1` (default) makes the media queue strictly linear: one local job at a time, whatever its kind, in the order the production plan lists them (grouped by model, so a model is loaded once). Memory is handed back as soon as each job ends: subprocess tools (FLUX, CosyVoice, h3, ffmpeg) exit; the ComfyUI adapter calls `/free` after every clip; Ollama drops the language model 30 s after our last call (`[llm.backends.ollama] keep_alive`, `"0"` = at once). What the system cannot release: the ACE-Step server keeps its models loaded while it runs (it has no unload call, and the system never stops a service) - stop it yourself when you are not making music.

## Environment variables

| Variable | Effect |
|---|---|
| `STORY_AGENT_HOME` | Data/config root |
| `STORY_AGENT_CONFIG_DIR` | Override the config directory |
| `STORY_AGENT_LOCALE` | `zh-CN` or `en` |
| `STORY_AGENT_<SERVICE>_URL` | Override a service URL, e.g. `STORY_AGENT_OLLAMA_URL`, `STORY_AGENT_ACESTEP_URL` |
| `STORY_AGENT_LLM_UNLOAD_POLICY` | `never|ask|auto` |
| `STORY_AGENT_COMPLIANCE` | `on|off` (also `1/0/true/false`); anything else is a config error |
| `STORY_AGENT_LEGACY_DB` | Source for the optional `db import-legacy` |
| `STORY_AGENT_ENABLE_FAKE` | `1` registers the fake adapter (tests/demos only) |

## Project overrides (`projects.settings`)

```json
{"compliance": {"enabled": false},
 "models": {"ltx-2.3-22b-distilled": {"fps": 24}}}
```

A project can switch compliance off or on regardless of the global value; unspecified keys inherit.

## Exit codes (CLI)

0 ok · 1 not found / health failing · 2 configuration · 3 migration · 4 legacy import · 5 spec locked · 6 export: a blocking QC check failed · **75 (`storyagent worker` / `storyagent serve` only): a restart was requested - `scripts/start.sh` starts both again** (`RESTART_EXIT_CODE`, `storyagent/restart.py`).


## 云端模型相关开关

`[runtime] allow_remote`(默认 false;项目设置 `allow_remote` 覆盖)、`max_remote_jobs`(默认 4)。云端模型条目与适配器配置见 `docs/CLOUD.md`。

接入你自己的工具(ComfyUI 工作流、命令行、HTTP 服务、插件):见 [CONNECTORS.md](CONNECTORS.md)。

The optional [oMLX/Qwen4 local default profile](examples/omlx/README.md) documents declared model catalogs, lazy loading and the one-time local inventory rescan boundary.


### Standalone Phosphene and ComfyUI

Phosphene opens with `open -a Phosphene`; Pinokio is not required. The packaged fallback endpoint is
`http://127.0.0.1:8930`. With `services.phosphene.discovery_dir = "~/.phosphene/servers"`, health probes,
the launch screen, control tools and existing HTTP adapter clients follow the standalone app's current port.
Only local `mac-app` records with a live PID and a canonical loopback URL are accepted. The configured endpoint
is used if no valid announcement exists; a health probe still has to succeed before the service is ready.
Explicit environment URLs always win. A runtime URL override also pins the address unless that same runtime
service block explicitly sets `discovery_dir`. An empty `discovery_dir` disables discovery.

ComfyUI starts through `launch.comfy` in its own Python environment (default checkout:
`~/myworkspace/ComfyUI`). Input/output folders remain `~/ComfyUI-Shared/input` and
`~/ComfyUI-Shared/output`; set `cwd` and `argv` for another installation. Opening either service does not submit
a generation job. A server being online does not verify a workflow's weights or output quality.
