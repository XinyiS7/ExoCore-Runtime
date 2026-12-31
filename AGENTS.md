# ExoCore-Runtime Agent Guide

This service is an outbound provider runtime. It must remain independent from Django and the ExoCore Python packages.

## Repository

- Independent repository: `git@github.com:XinyiS7/ExoCore-Runtime.git`, branch `main`.
- Extracted 2026-09-26 from the umbrella `ExoCore_Project` repository with full history preserved. The umbrella no longer tracks this directory; it now only holds cross-repo docs/scripts, nginx config and local data.
- The live worktree normally sits at `ExoCore_Project/ExoCore-Runtime/` as a nested independent checkout, so sibling paths such as `../ExoCore` or `../start_backend_with_runtime.ps1` belong to the umbrella and are local conveniences, not part of this repository.
- Pending work lives in `XinyiS7/ExoCore` GitHub issues (`gh issue list -R XinyiS7/ExoCore -l area:runtime`). Commits reference `refs XinyiS7/ExoCore#N`, never `fixes`/`closes`. Rules: `../ExoCore/AGENTS.md` §2 「待办」.
- Cross-repo plans that cover this service together with Django live in `ExoCore/Plan/` of the sibling `ExoCore` repository.

## Boundaries

- Do not import ExoCore, Django, AGY, Google SDK, MCP, or legacy `engines.bridge` code.
- Keep canonical Conversation/Message/Memory ownership in ExoCore. This service owns only provider transport state.
- Bind only to an IP address verified as loopback before Uvicorn starts.
- Never log or persist the bearer token.
- SQLite state and its event journal are the durable truth; in-memory adapters are not.
- A `sqlite3.Connection` context manager commits/rolls back but does not close the handle. Every connection owner must close explicitly so Windows restart/cleanup can release the database file.
- Milestone A fake behavior remains a deterministic test surface. Milestone B adds only the official AGY adapter (compatibility envelope `>=1.5.13,<1.7`, floor set by the 1.5.13 changelog in which a retried turn's result ends `SUCCESS`, XinyiS7/ExoCore#80; capture evidence covers the 1.2.4 baseline, 1.2.5 tool success/failure, 1.2.7 MCP behavior, and a 1.3.0 turn in `tests/fixtures/`; 1.4.x and 1.5.x were opened on Alicia's live official-CLI upgrades, XinyiS7/ExoCore#64 and #104, and 1.6.x on #178 zero-turn facts plus a live walkthrough; AGY 1.6.x login discovery needs the Runtime-created empty `.gemini/antigravity-unified-session` in each generation profile, never a copy of anything from the real home or its credentials, see README); never add API-key, SDK, Vertex, shell, or unofficial executable fallback.
- AGY profiles, custom agents, hooks, the staging workspace (`<generation root>/workspace/`), temp/cache roots, mailbox artifacts, and request-scoped turn-attachment staging (opaque `.blob` artifacts materialized into final request files) must remain generation-private under the configured provider data root. Retire deletes only that generation root.
- The AGY process work_dir (cwd) is the staging workspace unless `EXOCORE_RUNTIME_AGY_WORK_DIR` names an external directory; one value applies to every AGY session of the instance. An external work_dir is not generation-private: its ordinary files belong to the user and Runtime never registers, exports or cleans them. Its ambient `.agents` customizations (skills, rules, agents, hooks, manifests) are loaded by AGY and are outside the generation-private control plane — a boundary change Alicia approved (`Plan/AGY_Work_Dir_Externalization_Plan.md`, D2). `.agents/mcp_config.json` and `.agents/plugins` there are still rejected before spawn.
- `GET /v2/health` declares the exact ordered nine-item `RUNTIME_CAPABILITIES` list: `generation_state_only`, `durable_control_events`, `requested_effective_execution`, `strict_session_resume`, `request_journal_replay`, `turn_attachments`, `runtime_mcp_tool_manifest`, `generated_artifacts`, `background_execution_v1`. Clients must gate on exact equality instead of any static endpoint table.
- `background_execution_v1` (XinyiS7/ExoCore#191) marks one-shot generations with `GenerationSpec.background_execution`. Their text and thinking deltas are live-only: never journaled, never replayed, and numbered from 1 at the NDJSON boundary (`api.number_live_events`). The relay address and token exist only in `<generation root>/control/relay_auth.json`; keep them out of identity, argv, logs and SQLite. `none` and `relay_only` generations get no native tools and stay in the staging workspace. `native_and_relay` (wakeups) reuses the foreground g045 tools, permissions and external work_dir instead of keeping its own copy, and is refused with `background_work_dir_unconfigured` when no external work_dir is set. `RuntimeService.collect_background` is the only cleanup owner and works from `generations.execution_mode` alone (startup, then every 15 minutes).
- `turn_attachments` staging is request-scoped and bounded (5 files / 20 MiB each / 50 MiB total). Size/SHA256 are verified for every attachment before provider spawn; PNG/JPEG/WebP additionally require matching file signatures. Materialization is crash-idempotent, pre-send discard is idempotent, and registered requests refuse mutation with `request_registered`.
- `generated_artifacts` captures correlated `generate_image` results into generation-private snapshots and exports them only by opaque reference (`GET /v2/generations/{binding_id}/artifacts/{artifact_ref}/content`, one bounded read); capture failures become bounded `failed` artifact events and never rewrite provider terminal truth or rerun a generation. Retire deletes the snapshots with the generation root.
- `runtime_mcp_tool_manifest` is a lockstep per-turn contract. Runtime validates the ordered strict `name` / `eager` / `max_call_seconds` entries and digest, derives AGY config only from that received manifest, and keeps no ExoCore tool-name mirror. Every non-null tool timeout must satisfy `max_call_seconds < agy_idle_timeout <= agy_hard_timeout` (defaults `45 < 60 <= 1800`): every provider/tool lifecycle event restarts the idle wait, while hard timeout is only a 30-minute disaster ceiling. Deploy both repositories together with no active turn: stop both, update both, start Runtime before Django; either old/new pairing must fail closed at handshake/preflight and this checkpoint must not be split-pushed.
- An AGY `step_update` describes one attempt and never ends the turn by its state: an unmodeled state of a modeled step type (including `agent_response/ERROR`) becomes a bounded diagnostic note without a lifecycle event, because AGY retries internally. The provider's own terminal comes only from `result`: `SUCCESS` is done and every other status is `failed` (`agy_result_error`), even after streamed text. Turn stderr is diagnostic only (bounded, redacted `stderr_lines` in the private diagnostics; it never decides the terminal); EOF and timeouts remain transport `indeterminate`. One NDJSON line is capped by `max_frame_bytes` (16 MiB); an over-limit line on either stream is `agy_frame_oversize`, never a fake EOF. Malformed frames and unmodeled step types carrying a body still fail closed (XinyiS7/ExoCore#78, #80).
- SQLite owns send/bootstrap/terminal truth. AGY process ownership must survive Gateway hard exit through the Windows Job Object, and shutdown/retire must terminalize open requests before cleanup.
- Retired-generation housekeeping (XinyiS7/ExoCore#119): `RuntimeService.scan_once(now)` reclaims residue for `retired` generations older than 7 days, triggered by the startup catch-up scan and by one round per host-local maintenance window (Monday 03:00, shared constants in `service.py`). Every provider must implement `cleanup_retired(binding_id)`; the adapter shares one cleanup body with `retire()` and the artifact lock is taken only by those two entry points. Only sessions this instance still tracks can be force-closed; pre-restart orphans stay covered by the Windows Job Object, so no PID persistence is added.

## Commands

```bash
python.exe -m pip install -e .
python.exe -m unittest discover -s tests -v
python.exe -m exocore_runtime
```

Use Python 3.12 and ASCII double quotes in Python source.

⚠️ Probing the AGY CLI from Git Bash: MSYS rewrites arguments that start with `/`, so `agy -p /quota --output-format json` reaches the CLI as `C:/Program Files/Git/quota` and still exits 0 with the wrong semantics (same trap for REST paths and container paths). Prefix `MSYS_NO_PATHCONV=1`, or pass an argv list through `python.exe -c "import subprocess; subprocess.run([...])"`. Details: `ExoCore/AGENTS.md` §5.

Daily local launch (Alicia): `run-runtime` for this service (:8766) alongside `run-exocore` for Django — both are bash aliases in `~/.bashrc`; nginx runs as a persistent Docker container and is not part of the startup steps. The umbrella's `../start_backend_with_runtime.ps1` is an optional convenience wrapper only; do not present it as the normal startup path.
