# oMLX local infrastructure and Qwen4 default profile

This opt-in profile connects the existing OpenAI-compatible oMLX server. The backend catalog ships in Story Agent
with `services.omlx.enabled=false`; the files here opt a local machine into oMLX and set all base LLM roles to
`Qwen4-35B-A3B-Uncensored-oQ6e-mtp`. They do not start a server or load weights.

Merge these snippets into `<home>/config/{llm,services}.toml`, preserving unrelated tables. URL belongs to
`services.omlx`; use a root URL without `/v1`. If authentication is required, configure the backend's `api_key` in
private runtime configuration, not in these tracked examples. Runtime files and credentials must remain outside Git.
Existing database global role selections override config: change those through the language-model screen or CLI too.
Project selections and content-rating routes are more specific and remain authoritative.

## Loading contract

- Opening the page and selecting/saving a role use only `/v1/models` metadata. No warm-up completion or load call.
- `configured_models` is an offline declaration, separate from server-reported `models`. Declared models can be
  selected before a server comes online or rescans its directories. The UI labels them as declared/on-demand;
  registration does not prove server availability, resident state, inference success or quality.
- The first real generation uses `/v1/chat/completions` with the exact model ID. oMLX itself loads an available
  model lazily. Story Agent sends `chat_template_kwargs.enable_thinking=false` for this profile, alongside normal
  JSON-schema response format and token limits. MTP is controlled by oMLX's model settings, not by the filename
  or a fabricated OpenAI request parameter.
- Turning the service off blocks both inference and model tests at `LLMRouter.client`, including cached clients.
  API error `llm_backend_disabled` is distinct from connection failure. There is no automatic Ollama fallback.
- No launch entry is installed: bulk launch cannot start oMLX. Existing heavy-job admission and LLM-unload policy
  stay in effect. This change does not implement oMLX-specific resident-model eviction or a new benchmark.

## Local receipt, 2026-12-11

- Configured endpoint: `http://127.0.0.1:8399` (local settings, not the older 8082 wrapper).
- Installed CLI: `~/venvs/omlx/bin/omlx`; target directory:
  `~/models/omlx/Qwen4-35B-A3B-Uncensored-oQ6e-mtp`.
- Shard-index inventory: 10 shards, none missing, 45.37 GiB in shard files. Directory/index/file-size inspection
  only; no tensor read, content checksum or inference validation.
- A directory symlink for this exact model ID was added under `~/models/omlx-serve`. Target model settings already
  specify unpinned/non-default, thinking off and MTP on; those native settings were not changed.
- The running oMLX server's read-only inventory still contains only `Qwen4-35B-A3B-oQ6e-mtp`; that official model
  was already loaded before these actions. It was left alone. **The target needs one oMLX inventory rescan or
  restart when that service is idle before first use.** The installed admin reload implementation unloads existing
  engines and preloads pinned models, so no reload was executed during this wiring-only session.
- Local config and all 11 global base-role selections were changed to the target. Existing project overrides and
  rating routes were preserved. Prior runtime files/global selections are saved under
  `<home>/backups/omlx-default-20261211-073523/`; these may contain private config and are never committed.
- No local completion, explicit load/unload, benchmark, service startup/restart, download or production restart.
  Only authenticated GET model/status metadata was requested from the real server. Do not claim the target
  generated successfully or is resident yet.

## Validation and regression rule

Tests use temporary configuration/database instances and fake HTTP servers: disabled catalog/test/routed calls
make zero requests; enabled calls preserve the model ID, JSON schema and thinking option; local profile defaults
resolve without constructing clients; role selection before rescan saves without inference. A React component test
proves the registered model is visible/selectable and choosing it sends no model-test request. OpenAPI and generated
TypeScript include the new offline catalog field.

Rule: model discovery is not inference. Keep configured, discovered, resident and inference-validated states separate.
Never preload to validate wiring or refresh a shared server's model inventory from a read-only settings screen.
