# ExoCore Runtime Gateway

A provider-neutral loopback service for subscription-backed model transports. It owns only durable provider transport state; canonical conversation and memory data remain outside this service.

Repository: `XinyiS7/ExoCore-Runtime` — standalone since 2026-09-26, extracted from the umbrella `ExoCore_Project` repository with history preserved.

## Run

```bash
python.exe -m pip install -e .
export EXOCORE_RUNTIME_TOKEN="a-long-local-secret"
python.exe -m exocore_runtime
```

Defaults:

- bind: `127.0.0.1`
- port: `8766`
- state: platform-local `ExoCore-Runtime/runtime.sqlite3`
- provider artifacts: `providers/` beside the SQLite state file

`EXOCORE_RUNTIME_HOST` must be a literal loopback IP address. Non-loopback values are rejected before Uvicorn starts. `GET /v2/health` is public; all generation and turn routes require `Authorization: Bearer ...`.

Optional AGY configuration uses `EXOCORE_RUNTIME_AGY_EXECUTABLE`, `EXOCORE_RUNTIME_PROVIDER_DATA_ROOT`, and the bounded `EXOCORE_RUNTIME_AGY_*_TIMEOUT` variables defined in `RuntimeConfig`.

`EXOCORE_RUNTIME_AGY_WORK_DIR` (optional, existing absolute directory) sets the AGY process work_dir (cwd) for every session of the instance. Unset, the cwd is the generation-private staging workspace. Set, relative-path files the agent writes land there, stay user-owned and survive retire; generation-private state (profile, mailbox, control, staging workspace, captured artifacts) stays under the provider data root either way. AGY also loads ambient `.agents` customizations from that directory.

## Startup contract (Django + Runtime)

Daily local topology:

```text
Browser
  ↓
nginx :8080 / :8443          (persistent Docker container)
  ├─ serves the built frontend with SPA fallback
  └─ /api, /media → Django :8000
                         ↓
                   Runtime :8766
```

Django is normally started manually with `python manage.py runserver`. Subscription Runtime is a separate loopback service on `:8766`, with its own bearer and its own state file. nginx is the browser ingress and is outside this contract; `:8080/:8443` is not an alias of Django `:8000`, which is the API upstream it proxies to.

Runtime correctness depends on:

1. **Runtime URL alignment** - Django `SUBSCRIPTION_RUNTIME_URL` against Runtime `EXOCORE_RUNTIME_HOST` / `EXOCORE_RUNTIME_PORT`.
2. **Bearer alignment** - Django `SUBSCRIPTION_RUNTIME_TOKEN` against Runtime `EXOCORE_RUNTIME_TOKEN`.
3. **Django authorizes the intended Runtime preset** in `SUBSCRIPTION_RUNTIME_PRESET_ALLOWLIST` (the current local setup authorizes presets 1 and 8).
4. **Migrations current** - `python.exe manage.py migrate --check --noinput`.
5. **Exact health contract** - `GET /v2/health` returns `status=ok`, `schema_version=v2`, `protocol=subscription-runtime-v2` and all nine capabilities, in order: `generation_state_only`, `durable_control_events`, `requested_effective_execution`, `strict_session_resume`, `request_journal_replay`, `turn_attachments`, `runtime_mcp_tool_manifest`, `generated_artifacts`, `background_execution_v1`.

Startup check: `8000` and `8766` free -> migrate check -> start the Runtime -> `curl http://127.0.0.1:8766/v2/health` -> start Django with the matching URL and bearer.

Pre-send reconcile: a `runserver` reload session reconciles abandoned pre-send turns automatically in its `RUN_MAIN` child startup; a `--noreload` session has to run `python manage.py reconcile_runtime_presend` itself. The sweep assumes one serving Django process.

Token hygiene (not correctness): the bearer is process-scoped. The umbrella's `../start_backend_with_runtime.ps1` stays an optional convenience that starts both halves with one in-memory bearer; the daily flow above does not need it.

## Runtime providers

- `fake`: deterministic protocol and lifecycle fixture retained from Milestone A.
- `antigravity`: official AGY `>=1.5.13,<1.7` using consumer `account_default` authentication and the pinned `gemini-3.1-pro-high` model. Fixture versions are capture stamps rather than the compatibility ceiling: the repository retains a 1.2.4 baseline, 1.2.5 tool success/failure, 1.2.7 MCP evidence, and a 1.3.0 turn under `tests/fixtures/`; 1.4.x and 1.5.x were opened on Alicia's live official-CLI upgrades (XinyiS7/ExoCore#64 and #104), and 1.6.x on #178 zero-turn facts plus a live walkthrough. The floor is 1.5.13 because from that release a retried turn ends with result `SUCCESS`, so the Runtime treats every other status as a failed turn (XinyiS7/ExoCore#80). AGY may auto-update within the accepted minor line; the next minor still fails closed until fresh compatibility evidence widens the gate.
  - Sign-in marker (AGY 1.6.x, XinyiS7/ExoCore#178): AGY decides it is signed in from an empty `.gemini/antigravity-unified-session` under `USERPROFILE`. The Runtime writes its own empty marker into every generation profile on each prepare (atomic rewrite, so a missing, non-empty or symlinked marker heals) and verify requires an ordinary 0-byte file; a directory there fails closed with `agy_security_artifact_invalid`. The marker is created for every supported version. Security boundary: nothing is read or copied from the real home, no account, token or credential is copied (the OAuth credential stays in the Windows Credential Manager), and `HOME`, `USERPROFILE`, `AppData`, `XDG_*` and `TEMP` all stay pointed at the generation profile.

The AGY adapter has no API-key, Vertex, Python SDK, shell, or unofficial executable fallback. Each generation receives an isolated profile, custom agent, deny-all tool policy, a generation-private workspace (request-scoped attachment staging only), a one-shot PreInvocation mailbox, and a supervised process tree. SQLite remains the durable source for bootstrap, send, replay, cancellation, and terminal status.

Retiring a generation immediately stops its process and deletes only its generation-owned provider root. Completed journal replay remains available in SQLite. The adapter never deletes or copies the official Windows keyring or canonical ExoCore data.

### Dynamic Runtime MCP manifest

`runtime_mcp_tool_manifest` is a lockstep wire capability. Every turn carries an ordered ExoCore-owned `runtime_mcp_tools` manifest whose exact item fields are `name`, `eager`, and `max_call_seconds`. Runtime validates its bounded shape, uniqueness, canonical names, digest, and timeout budget, then materializes AGY `enabledTools` and eager entries solely from that manifest. Runtime intentionally keeps no mirror of ExoCore tool names; its own facts remain the MCP server identity, scoped permissions, and AGY-native tools.

The manifest participates in the turn request fingerprint and process execution options, not generation identity. A changed manifest disposes and respawns the AGY process once while resuming the same provider session. Every non-null `max_call_seconds` must be less than the configured AGY idle timeout, and idle must not exceed the disaster ceiling; defaults satisfy `45 < 60 <= 1800`. Provider and tool lifecycle events restart the 60-second inactivity wait, while the 30-minute ceiling remains a last-resort bound for a single turn.

Django and Runtime must deploy this capability together. With no active turn, stop both services, update both repositories, start Runtime first, verify the exact health capability list, then start Django. A new client with an old Runtime or an old client with a new Runtime fails closed at exact capability/preflight validation before a turn is sent; this checkpoint must not be split-pushed.

### Background execution

`background_execution_v1` is a lockstep capability like the manifest above: ExoCore compares the capability list for equality, so deploy both repositories together. A generation created with `background_execution` runs one ExoCore background activity. `tools_mode=none` launches the CLI without any tool; `relay_only` exposes exactly the turn manifest through ExoCore's loopback relay MCP server; `native_and_relay` (wakeups) adds that relay to the provider's foreground g045 tools and permissions. In every mode the cwd is the generation's own `workspace`, whether or not an external work_dir is configured: relative-path files are drafts that last as long as the session and are deleted with it, so a file worth keeping must be saved to an explicit path elsewhere. Sessions, staged originals and temporary files stay inside the generation root as well. Reply text is streamed once and never stored, so a broken stream cannot be resumed or replayed. Provider files are deleted on retire; leftovers are collected from SQLite at startup and every 15 minutes (idle for 60 minutes without an open request, or retired with files remaining).

### Turn attachments

Current-turn image, plain-text, WAV, and WebM attachments are staged before send and rendered into the closing current `User` turn of the provider stdin; earlier turns are never replayed.

- Capability is declared by the handshake: `turn_attachments` is part of the exact nine-item `RUNTIME_CAPABILITIES` / `GET /v2/health` list; clients must gate on that exact list instead of any static endpoint table.
- Staging uses an authenticated raw `PUT /v2/generations/{binding_id}/turns/{request_id}/attachments/{artifact_id}`, writing request-scoped opaque `.blob` artifacts under the generation workspace with atomic writes; a request accepts up to 5 files, 20 MiB each and 50 MiB total.
- Before provider spawn, size and SHA256 are verified for every attachment; PNG, JPEG, and WebP additionally require matching file signatures. Staged artifacts materialize crash-idempotently into the request's attachment directory, and only Runtime-owned absolute paths are projected into the rendered input.
- `DELETE /v2/generations/{binding_id}/turns/{request_id}/attachments` prunes pre-send staging idempotently; once the request is durably registered, both PUT and DELETE refuse with `request_registered` and leave bytes unchanged.
- Retire deletes only the generation-owned provider root, which holds every staging and materialized attachment artifact.

### Generated artifacts

Provider-generated images are captured from the correlated `generate_image` tool result, verified against the managed generation root, and snapshotted immutably under it as opaque `artifact_ref` entries (bounded metadata only; no paths or raw tool bodies on the wire). Authenticated clients read one snapshot with a single bounded `GET /v2/generations/{binding_id}/artifacts/{artifact_ref}/content`. A capture failure is exported as a bounded failed artifact event; provider tool errors stay provider tool errors, and the bridge never reruns a generation. Retire deletes every snapshot with the generation root, so any client-owned copy must be taken before retire.

## Housekeeping

A generation's `retired` status is durable and irreversible; a failed provider cleanup never rewrites it. The residue left by such a failure (a still-open provider process plus its generation-private root) is reclaimed by one idempotent maintenance scan:

- **Trigger**: one catch-up scan right after the Runtime starts, then one round per host-local maintenance window (Monday 03:00). The window is a shared Runtime constant, not a per-job schedule; both triggers call the same scan.
- **Selection**: only `retired` generations whose durable `updated_at` is at least 7 days old. `active`, `failed` and `starting` generations are never touched, and age never comes from directory mtimes.
- **Cleanup**: force-close any provider session this Runtime instance still tracks, drop its in-memory request proofs, then delete the generation-private root. A pre-restart orphan is already covered by the Windows Job Object, so no process IDs are persisted. `EXOCORE_RUNTIME_AGY_WORK_DIR` is user-owned and never deleted.
- **Failures**: logged as bounded warnings with a stable code (`agy_process_cleanup_failed`, `agy_job_cleanup_failed`, `agy_artifact_cleanup_failed`), isolated per generation, and retried on the next round. Generation rows are never deleted.
- **Reporting**: each round logs `scanned` / `succeeded` / `failed`. `succeeded` counts idempotent no-ops too, so it is not evidence that directories were removed; check the provider data root for that.

## Scope limits

This service does not import Django or ExoCore production packages and does not own Endpoint, AgentPreset, Conversation, Message, memory compaction, canonical attachment records or content (it only stages, materializes and retires request-scoped attachment bytes under the generation root), MCP, frontend behavior, or other provider adapters.
