"""Pi Runtime Provider Adapter over isolated `pi --mode rpc` and generation-private artifacts (Issue #153).

改动指南（Change Guide）:
- 隔离与零全局污染：Pi 进程始终以 `--mode rpc --offline --no-extensions --no-mcp
  --no-skills --no-prompt-templates --no-themes --no-context-files --no-approve`
  启动，仅通过白名单 `-e` 挂载 `exocore_extension.ts` / `builtin:tool-search` /
  已配置扩展；严禁调用会写 `~/.pi/agent/settings.json` 的 RPC 命令（改走启动参数与
  `session_before_compact` 取消），切模型/档位走 `PiProcessSupervisor.ensure()` 重启恢复。
- Provider-Neutral Tool Policy 与 Durable Recovery：所有 Pi generation 必带 non-null
  `RuntimeToolPolicy`，经 `CanonicalControlStore` 原子落盘 `<gen_root>/control/tool_policy.json`
  并纳入 `GenerationIdentity.tool_policy_sha256` 双向校验；每次 `prepare_turn` 前校验并自愈
  `<gen_root>/permissions.json`，缺损或篡改一律 `fatal_generation=True` fail-closed。
- 逻辑别名与每轮只读根：`standard` 模式下 `exocore_extension.ts` + `exocore_policy_gate.ts`
  仅接受小写逻辑别名（`personal/`、`agora/`、有效 `project/`、`turn_attachments/`、
  `turn_inspections/`），禁用 `bash`/`edit`/`write` 覆盖，仅允许 `agora/` 新建与 `append`；
  `<gen_root>/active_turn_ro_roots.json` 每次 `prepare_turn` 从空状态 exact-write，绝不跨轮合并。
- 终态认证与清理边界：以 `agent_settled` + `EphemeralMailbox.validate_receipt()` 认证终态；
  已认证的 `done`/`error` 必先持久化发布，mailbox 清理 OSError 仅记 residue 并在下轮 `prepare_turn`
  重试，绝不覆盖已认证终态。
- 扩展新 Pi 模型/provider：需先通过 `pi auth check` 与 `get_available_models` 双 Gate 实证，
  再登记 ExoCore `ModelEntry` 与 `engines/pi_execution_map.py`，不可用时 fail-closed 不回落。
- 测试：`tests/unit/test_tool_policy_and_pi_contracts.py`、`tests/integration/test_pi_adapter.py`。
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import sys
from uuid import uuid4

from exocore_runtime.contracts import (
    ATTACHMENT_EXTENSIONS,
    EffectiveResolution,
    GenerationSpec,
    ProcessExecutionOptions,
    ProviderEvent,
    ProviderGeneration,
    RuntimeMcpTool,
    RuntimeToolPolicy,
    TurnRequest,
    generation_identity,
    background_execution_identity_digest,
    generation_identity_parts,
    project_rules_identity_digest,
    runtime_mcp_manifest_sha256,
    system_instructions_sha256,
    tool_policy_canonical_json,
    tool_policy_identity_digest,
)
from exocore_runtime.errors import (
    GeneratedArtifactUnavailableError,
    InvalidRequestError,
    ProviderAdapterError,
)
from exocore_runtime.providers.attachments import AttachmentStore
from exocore_runtime.providers.background import (
    BACKGROUND_MCP_SERVER_NAME,
    BackgroundPolicy,
    background_work_dir,
    load_background_policy,
    pi_tool_name,
    relay_server_launch,
    require_background_identity,
    write_background_policy,
)
from exocore_runtime.providers.base import (
    ProviderCancelOutcome,
    ProviderCancelReceipt,
)
from exocore_runtime.providers.control import (
    PROJECT_RULES_ARTIFACT,
    TOOL_POLICY_CANONICAL_NAME,
    CanonicalControlStore,
)
from exocore_runtime.providers.ephemeral_mailbox import EphemeralMailbox
from exocore_runtime.providers.mcp_policy import MCP_SERVER_NAME
from exocore_runtime.providers.pi.capabilities import (
    LAUNCH_ENVIRONMENT_REVISION,
    SECURITY_POLICY_REVISION,
    resolve_execution,
)
from exocore_runtime.providers.pi.process import (
    PiGenerationLayout,
    PiProcessSupervisor,
)
from exocore_runtime.providers.transcript import (
    _model_attachment_ref,
    _render_bootstrap_context,
    _render_delta_sections,
    _turn_section,
)
from exocore_runtime.state_store import GenerationRecord


_LOGGER = logging.getLogger(__name__)
_EXTENDED_PATH_PREFIX = "\\\\?\\"
_PROJECT_RULES_HEADING = "## ExoCore Project Rules"
_PROJECT_RULES_BLOCK_PREFIX = "\n\n" + _PROJECT_RULES_HEADING + "\n\n"

PI_SUPPORTED_ATTACHMENT_MIMES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "text/plain",
    }
)
_PI_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})
# Above ExoCore's own longest tool deadline (90 s drawer), so the tool's real
# outcome reaches the model; below the 300 s idle limit of a silent turn.
_BACKGROUND_MCP_TIMEOUT_SECONDS = 240


def _extended_delete_path(root: Path) -> str:
    text = str(root)
    if os.name != "nt" or text.startswith(_EXTENDED_PATH_PREFIX):
        return text
    if text.startswith("\\\\"):
        return _EXTENDED_PATH_PREFIX + "UNC" + text[1:]
    return _EXTENDED_PATH_PREFIX + text


def _render_pi_system_prompt(
    system_instructions: str,
    project_rules: str | None = None,
) -> str:
    body = system_instructions.strip()
    if project_rules is None:
        return body + "\n"
    return body + _PROJECT_RULES_BLOCK_PREFIX + project_rules + "\n"


def _extract_pi_system_instructions(
    rendered: str,
    *,
    project_rules: str | None = None,
) -> str:
    if not rendered.endswith("\n"):
        raise ValueError("Pi system prompt framing is invalid")
    middle = rendered[:-1]
    if project_rules is None:
        instructions = middle
    else:
        ending = _PROJECT_RULES_BLOCK_PREFIX + project_rules
        if not middle.endswith(ending):
            raise ValueError("Pi system prompt project rules section is invalid")
        instructions = middle[: -len(ending)]
    if not instructions or instructions != instructions.strip():
        raise ValueError("Pi system prompt instructions are invalid")
    return instructions


def _render_pi_user_prompt(
    request: TurnRequest,
    *,
    is_first_turn: bool,
    attachment_display_paths: Mapping[str, str] | None = None,
) -> str:
    if not request.attachments:
        current = request.user_message
    else:
        paths = dict(attachment_display_paths or {})
        expected = {att.artifact_id for att in request.attachments}
        if set(paths) != expected:
            raise ValueError("attachment path mapping does not match request")
        lines = [
            request.user_message,
            "",
            "Files supplied by the user for this turn (read with `read` when relevant):",
        ]
        for index, attachment in enumerate(request.attachments, start=1):
            lines.append(
                f"{index}. name={json.dumps(attachment.display_name, ensure_ascii=False)} "
                f"ref={json.dumps(_model_attachment_ref(attachment.artifact_id))} "
                f"mime={attachment.mime_type} "
                f"path={json.dumps(paths[attachment.artifact_id], ensure_ascii=False)}"
            )
        current = "\n".join(lines)

    if not is_first_turn and not request.continuity_delta and not request.attachments:
        return current
    if is_first_turn:
        if request.bootstrap_context is None:
            raise ValueError("first turn requires bootstrap context")
        sections = _render_bootstrap_context(request.bootstrap_context)
    else:
        sections = []
    sections.extend(_render_delta_sections(request.continuity_delta))
    sections.append(_turn_section("user", current))
    return "\n\n".join(sections)


@dataclass
class _PiRequestState:
    request_id: str
    mailbox: EphemeralMailbox
    payload_hash: str
    prompt_message: str
    images: list[dict[str, str]]
    active_turn_roots_path: Path
    certification_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    certified_terminal: ProviderEvent | None = None
    mailbox_cleaned: bool = False


class PiAdapter:
    """RuntimeProviderAdapter for local Pi CLI (`--mode rpc`)."""

    def __init__(
        self,
        data_root: Path,
        supervisor: PiProcessSupervisor,
        *,
        memory_mcp_root: Path,
        mailbox_ttl_seconds: float = 120.0,
        work_dir: Path | None = None,
    ) -> None:
        self.data_root = (Path(data_root).resolve() / "pi").resolve()
        self.work_dir = Path(work_dir).resolve() if work_dir is not None else None
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.supervisor = supervisor
        self.memory_mcp_root = Path(memory_mcp_root).resolve()
        memory_server_marker = (
            self.memory_mcp_root / "engines" / "mcp" / "servers" / "memory" / "server.py"
        )
        if not self.memory_mcp_root.is_dir() or not memory_server_marker.is_file():
            raise ValueError(
                "memory MCP root must contain engines/mcp/servers/memory/server.py"
            )
        self.memory_mcp_python = str(Path(sys.executable).resolve())
        self.mailbox_ttl_seconds = mailbox_ttl_seconds
        self._requests: dict[tuple[str, str], _PiRequestState] = {}
        self._mailbox_cleanup_residue: set[str] = set()
        self._artifact_locks: dict[str, asyncio.Lock] = {}
        self._artifact_locks_guard = asyncio.Lock()
        self._shutting_down = False
        self._cleanup_stale_turn_state()

    def resolve_execution(
        self,
        requested_model_id: str,
        requested_thinking_level: str,
        provider_model_slug: str | None = None,
    ) -> EffectiveResolution:
        return resolve_execution(
            requested_model_id,
            requested_thinking_level,
            provider_model_slug=provider_model_slug,
        )

    def stage_generation(self, binding_id: str, spec: GenerationSpec) -> None:
        if spec.runtime_kind != "pi":
            raise ProviderAdapterError("pi_generation_spec_invalid", fatal_generation=True)
        if spec.background_execution is not None:
            self._stage_background(binding_id, spec)
            return
        if spec.tool_policy is None:
            raise ProviderAdapterError("pi_tool_policy_required", fatal_generation=True)
        self._ensure_generation_artifacts(binding_id, spec)

    async def stage_attachment(
        self,
        binding_id: str,
        request_id: str,
        artifact_id: str,
        data: bytes,
        *,
        guard: Callable[[], None],
    ) -> None:
        lock = await self._artifact_lock(binding_id)
        async with lock:
            guard()
            AttachmentStore(self._generation_root(binding_id)).stage(
                request_id,
                artifact_id,
                data,
            )

    async def discard_attachments(
        self,
        binding_id: str,
        request_id: str,
        *,
        guard: Callable[[], None],
    ) -> None:
        lock = await self._artifact_lock(binding_id)
        async with lock:
            guard()
            AttachmentStore(self._generation_root(binding_id)).discard(request_id)

    async def stage_inspection(
        self,
        binding_id: str,
        request_id: str,
        inspection_id: str,
        mime_type: str,
        data: bytes,
        *,
        guard: Callable[[], None],
    ) -> Path:
        if mime_type not in PI_SUPPORTED_ATTACHMENT_MIMES:
            raise InvalidRequestError("Pi runtime does not support this inspection MIME type")
        lock = await self._artifact_lock(binding_id)
        async with lock:
            guard()
            root = self._generation_root(binding_id)
            staged = AttachmentStore(root).stage_inspection(
                request_id,
                inspection_id,
                mime_type,
                data,
            )
            self._attach_turn_inspection_root(
                root,
                request_id=request_id,
                turn_inspections=str(staged.parent),
            )
            return staged

    async def discard_inspections(self, binding_id: str, request_id: str) -> None:
        lock = await self._artifact_lock(binding_id)
        async with lock:
            root = self._generation_root(binding_id)
            AttachmentStore(root).discard_inspections(request_id)
            self._clear_active_turn_ro_roots(root)

    async def read_generated_artifact(
        self,
        binding_id: str,
        artifact_ref: str,
    ) -> tuple[dict, bytes]:
        raise GeneratedArtifactUnavailableError()

    @staticmethod
    def validate_turn_request(request: TurnRequest) -> None:
        for attachment in request.attachments:
            if attachment.mime_type not in PI_SUPPORTED_ATTACHMENT_MIMES:
                raise InvalidRequestError(
                    "Pi runtime does not support this attachment MIME type"
                )

    async def prepare_turn(
        self,
        generation: GenerationRecord,
        request: TurnRequest,
        options: ProcessExecutionOptions,
        *,
        is_first_turn: bool,
    ) -> ProviderGeneration:
        self.validate_turn_request(request)

        binding_id = generation.binding_id
        request_id = str(request.request_id)
        mailbox: EphemeralMailbox | None = None
        acquired: ProviderGeneration | None = None
        root = self._generation_root(binding_id)
        try:
            lock = await self._artifact_lock(binding_id)
            async with lock:
                if self._shutting_down:
                    raise ProviderAdapterError("pi_adapter_shutting_down", fatal_generation=True)
                self._validate_mcp_manifest(request.runtime_mcp_tools, options)
                load_layout = (
                    self._load_background_layout
                    if generation.is_background
                    else self._load_layout
                )
                layout = load_layout(generation, options, request.runtime_mcp_tools)
                materialized = AttachmentStore(root).materialize(
                    request_id, request.attachments
                )
                images: list[dict[str, str]] = []
                display_paths: dict[str, str] = {}
                attachment_dir = (
                    str((root / "workspace" / request_id / "attachments").resolve())
                    if materialized
                    else None
                )
                # Always replace the per-turn roots snapshot from an empty base so
                # stale aliases (e.g. a previous turn's turn_inspections) can never
                # leak across turns even if a prior unlink failed.
                if layout.tool_policy is not None:
                    self._replace_active_turn_ro_roots(
                        root,
                        request_id=request_id,
                        turn_attachments=attachment_dir,
                    )

                for att in request.attachments:
                    abs_path = materialized[att.artifact_id]
                    ext = ATTACHMENT_EXTENSIONS[att.mime_type]
                    if (
                        layout.tool_policy is not None
                        and layout.tool_policy.agent_type == "standard"
                    ):
                        # Never expose host absolute paths to standard-tier models.
                        display_paths[att.artifact_id] = f"turn_attachments/{att.artifact_id}{ext}"
                    else:
                        display_paths[att.artifact_id] = str(abs_path)
                    if att.mime_type in _PI_IMAGE_MIMES:
                        b64 = base64.b64encode(abs_path.read_bytes()).decode("ascii")
                        images.append(
                            {
                                "type": "image",
                                "data": b64,
                                "mimeType": att.mime_type,
                            }
                        )

                acquired, session_file = await self.supervisor.ensure(layout)
                self._update_provider_session(
                    binding_id,
                    acquired.provider_session_id,
                    session_file=session_file,
                )
                mailbox = self._mailbox(binding_id)
                if binding_id in self._mailbox_cleanup_residue:
                    # Retry clearing post-terminal mailbox residue from an earlier
                    # turn so transient cleanup errors never permanently block new turns.
                    mailbox.cleanup_request()
                    self._mailbox_cleanup_residue.discard(binding_id)
                payload_hash = mailbox.prepare(request_id, request.ephemeral_current)
                prompt_message = _render_pi_user_prompt(
                    request,
                    is_first_turn=is_first_turn,
                    attachment_display_paths=display_paths if request.attachments else None,
                )
                self._requests[(binding_id, request_id)] = _PiRequestState(
                    request_id=request_id,
                    mailbox=mailbox,
                    payload_hash=payload_hash,
                    prompt_message=prompt_message,
                    images=images,
                    active_turn_roots_path=layout.active_turn_ro_roots_path,
                )
        except asyncio.CancelledError as original_error:
            try:
                self._cleanup_presend_payloads(binding_id, request_id, mailbox)
            except OSError:
                original_error.add_note("pre-send mailbox cleanup also failed")
            raise
        except InvalidRequestError:
            raise
        except ProviderAdapterError as original_error:
            try:
                self._cleanup_presend_payloads(binding_id, request_id, mailbox)
            except OSError as cleanup_error:
                failure = ProviderAdapterError(
                    "ephemeral_presend_cleanup_failed",
                    fatal_generation=True,
                )
                try:
                    await self.supervisor.close_binding(binding_id, force=True)
                except BaseException:
                    failure.add_note("process cleanup also failed")
                raise failure from cleanup_error
            if original_error.fatal_generation:
                try:
                    await self.supervisor.close_binding(binding_id, force=True)
                except BaseException:
                    original_error.add_note("process cleanup also failed")
            raise
        except Exception as exc:
            try:
                self._cleanup_presend_payloads(binding_id, request_id, mailbox)
            except OSError as cleanup_error:
                failure = ProviderAdapterError(
                    "ephemeral_presend_cleanup_failed",
                    fatal_generation=True,
                )
                try:
                    await self.supervisor.close_binding(binding_id, force=True)
                except BaseException:
                    failure.add_note("process cleanup also failed")
                raise failure from cleanup_error
            failure = ProviderAdapterError("pi_turn_prepare_failed", fatal_generation=True)
            try:
                await self.supervisor.close_binding(binding_id, force=True)
            except BaseException:
                failure.add_note("process cleanup also failed")
            raise failure from exc
        if acquired is None:
            raise ProviderAdapterError("pi_process_not_ready")
        return acquired

    async def stream_turn(
        self,
        binding_id: str,
        request: TurnRequest,
    ) -> AsyncIterator[ProviderEvent]:
        request_id = str(request.request_id)
        state = self._requests.get((binding_id, request_id))
        if state is None:
            raise ProviderAdapterError(
                "pi_turn_not_prepared",
                terminal_status="indeterminate",
            )
        deferred_usage: list[ProviderEvent] = []
        original_failure: BaseException | None = None

        def _record_session_file(path: Path) -> None:
            try:
                self._persist_session_file(binding_id, path)
            except Exception:
                _LOGGER.warning("Failed to persist Pi session_file for binding=%s", binding_id)

        try:
            async with aclosing(
                self.supervisor.stream_turn(
                    binding_id,
                    request_id,
                    prompt_message=state.prompt_message,
                    images=state.images,
                    on_session_file=_record_session_file,
                )
            ) as provider_stream:
                async for event in provider_stream:
                    if event.event_type == "usage":
                        deferred_usage.append(event)
                        continue
                    if event.event_type in {"done", "error"}:
                        certified = await self._certify_request(binding_id, request_id, event)
                        for usage in deferred_usage:
                            yield usage
                        yield certified
                        return
                    yield event
        except asyncio.CancelledError as exc:
            original_failure = exc
            raise
        except ProviderAdapterError as exc:
            original_failure = exc
            if exc.fatal_generation:
                try:
                    await self.supervisor.close_binding(binding_id, force=True)
                except BaseException:
                    exc.add_note("process cleanup also failed")
            raise
        except BaseException as exc:
            original_failure = exc
            raise
        finally:
            self._finalize_request_stream(binding_id, request_id, original_failure)

    async def cancel(self, binding_id: str, request_id: str) -> ProviderCancelReceipt:
        lock = await self._artifact_lock(binding_id)
        async with lock:
            state = self._requests.get((binding_id, request_id))
            if state is not None and state.certified_terminal is not None:
                return ProviderCancelReceipt(
                    ProviderCancelOutcome.NATURAL_TERMINAL_READY,
                    state.certified_terminal,
                )
            candidate = self.supervisor.request_candidate(binding_id, request_id)
            if candidate is not None:
                certified = await self._certify_request(binding_id, request_id, candidate)
                return ProviderCancelReceipt(
                    ProviderCancelOutcome.NATURAL_TERMINAL_READY,
                    certified,
                )
            abandoned = await self.supervisor.settle_abandonment(binding_id, request_id)
            if abandoned == "disposed":
                return ProviderCancelReceipt(ProviderCancelOutcome.CANCELLED_ABANDONED)
            outcome = await self.supervisor.dispose_request(binding_id, request_id)
            if state is not None:
                self._cleanup_state_mailbox(state)
                self._clear_active_turn_ro_roots(self._generation_root(binding_id))
            if outcome == "active":
                return ProviderCancelReceipt(ProviderCancelOutcome.CANCELLED_ACTIVE)
            if outcome == "prestart" and state is not None:
                self._requests.pop((binding_id, request_id), None)
                return ProviderCancelReceipt(ProviderCancelOutcome.CANCELLED_PRESTART)
            abandoned = await self.supervisor.settle_abandonment(binding_id, request_id)
            if abandoned == "disposed":
                return ProviderCancelReceipt(ProviderCancelOutcome.CANCELLED_ABANDONED)
            if state is not None:
                self._requests.pop((binding_id, request_id), None)
            return ProviderCancelReceipt(ProviderCancelOutcome.OWNERSHIP_UNKNOWN)

    def reclaim_request(self, binding_id: str, request_id: str) -> None:
        self._requests.pop((binding_id, request_id), None)
        self.supervisor.discard_request_proofs(binding_id, request_id)

    async def retire(self, binding_id: str, reason: str) -> None:
        lock = await self._artifact_lock(binding_id)
        async with lock:
            await self._cleanup_generation(binding_id, force=False)

    async def cleanup_retired(self, binding_id: str) -> None:
        lock = await self._artifact_lock(binding_id)
        async with lock:
            await self._cleanup_generation(binding_id, force=True)

    def background_tools_mode(self, binding_id: str) -> str:
        return load_background_policy(self._generation_root(binding_id)).tools_mode

    async def cleanup_background(self, binding_id: str) -> None:
        await self.cleanup_retired(binding_id)

    async def _cleanup_generation(self, binding_id: str, *, force: bool) -> None:
        await self.supervisor.close_binding(binding_id, force=force)
        for key in [k for k in self._requests if k[0] == binding_id]:
            self._requests.pop(key, None)
        self.supervisor.discard_binding_proofs(binding_id)
        root = self._generation_root(binding_id)
        if root.exists():
            try:
                shutil.rmtree(_extended_delete_path(root))
            except OSError as exc:
                raise ProviderAdapterError("pi_artifact_cleanup_failed") from exc

    async def shutdown(self) -> None:
        self._shutting_down = True
        async with self._artifact_locks_guard:
            locks = tuple(self._artifact_locks.values())
        for lock in locks:
            async with lock:
                pass
        supervisor_failure: BaseException | None = None
        try:
            await self.supervisor.shutdown()
        except BaseException as exc:
            supervisor_failure = exc
        mailbox_failures: list[OSError] = []
        for state in tuple(self._requests.values()):
            if state.mailbox_cleaned:
                continue
            try:
                state.mailbox.cleanup_request()
                state.mailbox_cleaned = True
            except OSError as exc:
                mailbox_failures.append(exc)
        self._requests.clear()
        if supervisor_failure is not None:
            if mailbox_failures:
                supervisor_failure.add_note("ephemeral mailbox cleanup also failed")
            raise supervisor_failure
        if mailbox_failures:
            raise ProviderAdapterError("ephemeral_cleanup_failed") from mailbox_failures[0]

    async def _certify_request(
        self,
        binding_id: str,
        request_id: str,
        candidate: ProviderEvent | None,
    ) -> ProviderEvent:
        state = self._requests.get((binding_id, request_id))
        if state is None:
            raise ProviderAdapterError(
                "pi_turn_not_prepared",
                terminal_status="indeterminate",
            )
        async with state.certification_lock:
            if state.certified_terminal is not None:
                return state.certified_terminal
            failure: ProviderAdapterError | None = None
            try:
                state.mailbox.validate_receipt(request_id, state.payload_hash)
            except ProviderAdapterError as exc:
                failure = exc
            if failure is not None:
                certified = ProviderEvent(
                    event_type="error",
                    payload={"code": failure.code},
                    terminal_status=failure.terminal_status,
                )
                if failure.fatal_generation:
                    try:
                        await self.supervisor.close_binding(binding_id, force=True)
                    except BaseException:
                        failure.add_note("process cleanup also failed")
            else:
                if candidate is None:
                    candidate = self.supervisor.request_candidate(binding_id, request_id)
                if candidate is None:
                    raise ProviderAdapterError(
                        "pi_terminal_candidate_missing",
                        terminal_status="indeterminate",
                    )
                certified = candidate
            # Commit certified provider terminal BEFORE auxiliary mailbox cleanup:
            # a post-certification cleanup OSError must never rewrite or discard
            # already-certified provider terminal truth (F-01).
            state.certified_terminal = certified
            self._best_effort_post_terminal_mailbox_cleanup(
                binding_id, request_id, state
            )
            return certified

    def _best_effort_post_terminal_mailbox_cleanup(
        self,
        binding_id: str,
        request_id: str,
        state: _PiRequestState,
    ) -> None:
        if state.mailbox_cleaned:
            return
        try:
            state.mailbox.cleanup_request()
            state.mailbox_cleaned = True
            self._mailbox_cleanup_residue.discard(binding_id)
        except OSError as cleanup_error:
            self._mailbox_cleanup_residue.add(binding_id)
            _LOGGER.warning(
                "Pi post-certification mailbox cleanup deferred: binding=%s request=%s error=%s",
                binding_id,
                request_id,
                type(cleanup_error).__name__,
            )

    def _finalize_request_stream(
        self,
        binding_id: str,
        request_id: str,
        original_failure: BaseException | None,
    ) -> None:
        state = self._requests.get((binding_id, request_id))
        if state is None:
            return
        self._clear_active_turn_ro_roots(state.active_turn_roots_path.parent)
        if state.mailbox_cleaned:
            return
        if state.certified_terminal is not None:
            # Terminal truth is already certified and published; retry cleanup
            # best-effort without turning a completed turn into a failure.
            self._best_effort_post_terminal_mailbox_cleanup(
                binding_id, request_id, state
            )
            return
        try:
            state.mailbox.cleanup_request()
            state.mailbox_cleaned = True
            self._mailbox_cleanup_residue.discard(binding_id)
        except OSError as cleanup_error:
            self._mailbox_cleanup_residue.add(binding_id)
            if original_failure is None:
                raise ProviderAdapterError("ephemeral_cleanup_failed") from cleanup_error
            original_failure.add_note("ephemeral mailbox cleanup also failed")

    @staticmethod
    def _cleanup_state_mailbox(state: _PiRequestState) -> None:
        if state.mailbox_cleaned:
            return
        try:
            state.mailbox.cleanup_request()
            state.mailbox_cleaned = True
        except OSError as cleanup_error:
            raise ProviderAdapterError("ephemeral_cleanup_failed") from cleanup_error

    def _cleanup_presend_payloads(
        self,
        binding_id: str,
        request_id: str,
        mailbox: EphemeralMailbox | None,
    ) -> None:
        root = self._generation_root(binding_id)
        self._clear_active_turn_ro_roots(root)
        if mailbox is not None:
            mailbox.cleanup_request()
        else:
            EphemeralMailbox.cleanup_payload_files(root / "mailbox")
        try:
            AttachmentStore(root).prune(request_id)
        except Exception as exc:
            raise OSError("attachment pre-send cleanup failed") from exc

    async def _artifact_lock(self, binding_id: str) -> asyncio.Lock:
        async with self._artifact_locks_guard:
            return self._artifact_locks.setdefault(binding_id, asyncio.Lock())

    def _ensure_generation_artifacts(
        self,
        binding_id: str,
        spec: GenerationSpec,
    ) -> None:
        assert spec.tool_policy is not None
        root = self._generation_root(binding_id)
        metadata_path = root / "generation.json"
        system_prompt_text = _render_pi_system_prompt(
            spec.system_instructions,
            spec.project_rules,
        )
        system_prompt_hash = hashlib.sha256(system_prompt_text.encode("utf-8")).hexdigest()
        identity_hash = generation_identity(spec)
        policy_json = tool_policy_canonical_json(spec.tool_policy)
        policy_digest = tool_policy_identity_digest(spec.tool_policy)
        assert policy_digest is not None
        rules_digest = project_rules_identity_digest(spec.project_rules)

        expected: dict[str, object] = {
            "schema_version": "v2",
            "binding_id": binding_id,
            "runtime_kind": "pi",
            "bootstrap_fingerprint": spec.bootstrap_fingerprint,
            "system_instructions_sha256": system_instructions_sha256(spec.system_instructions),
            "generation_id": self._generation_id(binding_id, identity_hash),
            "identity_hash": identity_hash,
            "system_prompt_sha256": system_prompt_hash,
            "project_rules_present": spec.project_rules is not None,
            "tool_policy_present": True,
            "tool_policy_sha256": policy_digest,
        }
        if rules_digest is not None:
            expected["project_rules_sha256"] = rules_digest

        if metadata_path.exists():
            metadata = self._read_json(metadata_path)
            if any(metadata.get(key) != value for key, value in expected.items()):
                raise ProviderAdapterError("pi_artifact_identity_mismatch", fatal_generation=True)
        else:
            metadata = {**expected, "provider_session_id": None, "session_file": None}

        self._ensure_directories(root)
        CanonicalControlStore(root).write_canonical(TOOL_POLICY_CANONICAL_NAME, policy_json)
        if spec.project_rules is not None:
            CanonicalControlStore(root).write_canonical(
                PROJECT_RULES_ARTIFACT.canonical_name,
                spec.project_rules,
            )
        self._atomic_write_text(root / "permissions.json", policy_json)
        self._atomic_write_text(root / "system_prompt.md", system_prompt_text)
        EphemeralMailbox(
            root / "mailbox",
            binding_id=binding_id,
            generation_id=str(metadata["generation_id"]),
            ttl_seconds=self.mailbox_ttl_seconds,
        )
        self._atomic_write_json(metadata_path, metadata)

    def _stage_background(self, binding_id: str, spec: GenerationSpec) -> None:
        assert spec.background_execution is not None
        root = self._generation_root(binding_id)
        # Refuse before the relay token or any other file is written.
        background_work_dir(spec.background_execution, root, self.work_dir)
        metadata_path = root / "generation.json"
        prompt = _render_pi_system_prompt(spec.system_instructions, spec.project_rules)
        identity_hash = generation_identity(spec)
        expected: dict[str, object] = {
            "tool_policy_present": spec.tool_policy is not None,
            "schema_version": "v2",
            "binding_id": binding_id,
            "runtime_kind": "pi",
            "bootstrap_fingerprint": spec.bootstrap_fingerprint,
            "system_instructions_sha256": system_instructions_sha256(
                spec.system_instructions
            ),
            "generation_id": self._generation_id(binding_id, identity_hash),
            "identity_hash": identity_hash,
            "system_prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "project_rules_sha256": project_rules_identity_digest(spec.project_rules),
            "background_execution_sha256": background_execution_identity_digest(
                spec.background_execution.tools_mode
            ),
        }
        if metadata_path.exists():
            metadata = self._read_json(metadata_path)
            if any(metadata.get(key) != value for key, value in expected.items()):
                raise ProviderAdapterError("pi_artifact_identity_mismatch", fatal_generation=True)
        else:
            metadata = {**expected, "provider_session_id": None, "session_file": None}
        self._ensure_directories(root)
        write_background_policy(root, spec.background_execution)
        if spec.tool_policy is not None:
            CanonicalControlStore(root).write_canonical(
                TOOL_POLICY_CANONICAL_NAME, tool_policy_canonical_json(spec.tool_policy)
            )
        self._atomic_write_text(root / "system_prompt.md", prompt)
        EphemeralMailbox(
            root / "mailbox",
            binding_id=binding_id,
            generation_id=str(metadata["generation_id"]),
            ttl_seconds=self.mailbox_ttl_seconds,
        )
        self._atomic_write_json(metadata_path, metadata)

    def _load_background_layout(
        self,
        generation: GenerationRecord,
        options: ProcessExecutionOptions,
        mcp_manifest: tuple[RuntimeMcpTool, ...],
    ) -> PiGenerationLayout:
        """Authenticate a one-shot generation; nothing is rebuilt or healed."""

        self._validate_process_options(options)
        root = self._generation_root(generation.binding_id)
        metadata = self._read_json(root / "generation.json")
        self._require_matching_identity_fields(generation, metadata)
        policy = load_background_policy(root)
        tool_policy, policy_json = (
            self._canonical_tool_policy(root, metadata) if policy.native else (None, "")
        )
        require_background_identity(generation, metadata, policy, tool_policy)
        system_prompt_path = root / "system_prompt.md"
        try:
            prompt_digest = hashlib.sha256(system_prompt_path.read_bytes()).hexdigest()
        except OSError as exc:
            raise ProviderAdapterError("pi_system_prompt_invalid", fatal_generation=True) from exc
        if prompt_digest != metadata.get("system_prompt_sha256"):
            raise ProviderAdapterError("pi_system_prompt_invalid", fatal_generation=True)
        self._ensure_directories(root)
        permissions_path = root / "permissions.json"
        if tool_policy is not None:
            self._heal_permissions_file(permissions_path, policy_json)
        else:
            self._atomic_write_json(
                permissions_path,
                {
                    "mode": "background",
                    "allowed_tools": [pi_tool_name(tool) for tool in mcp_manifest],
                },
            )
        mcp_config_path = root / "mcp_config.json"
        self._atomic_write_json(
            mcp_config_path, self._background_mcp_config(root, policy, mcp_manifest)
        )
        return PiGenerationLayout(
            binding_id=generation.binding_id,
            generation_id=str(metadata["generation_id"]),
            root=root,
            work_dir=background_work_dir(policy, root, self.work_dir),
            sessions_dir=root / "sessions",
            mailbox_root=root / "mailbox",
            system_prompt_path=system_prompt_path,
            system_prompt_sha256=prompt_digest,
            permissions_path=permissions_path,
            active_turn_ro_roots_path=root / "active_turn_ro_roots.json",
            mcp_config_path=mcp_config_path,
            mcp_log_path=root / "mcp.log",
            mcp_config_sha256=hashlib.sha256(mcp_config_path.read_bytes()).hexdigest(),
            tool_policy=tool_policy,
            tool_policy_sha256=str(metadata["background_execution_sha256"]),
            provider_session_id=metadata.get("provider_session_id"),
            session_file=self._resolve_session_file(root, metadata, generation),
            execution_options=options,
            mcp_tool_names=tuple(tool.name for tool in mcp_manifest),
            background=policy,
        )

    def _background_mcp_config(
        self,
        root: Path,
        policy: BackgroundPolicy,
        mcp_manifest: tuple[RuntimeMcpTool, ...],
    ) -> dict[str, object]:
        servers: list[dict[str, object]] = []
        if policy.has_tools:
            launch = relay_server_launch(
                root, python=self.memory_mcp_python, mcp_root=self.memory_mcp_root
            )
            servers.append(
                {
                    "name": BACKGROUND_MCP_SERVER_NAME,
                    "source": "exocore-runtime",
                    "scope": "extension",
                    "config": {
                        "type": "stdio",
                        **launch,
                        "enabled": True,
                        "exposure": "hidden",
                        "toolExposure": {tool.name: "direct" for tool in mcp_manifest},
                        "timeout": _BACKGROUND_MCP_TIMEOUT_SECONDS,
                        "description": "ExoCore background activity tools",
                    },
                }
            )
        return {"servers": servers, "autoEnableCodemode": False, "errors": []}

    def _load_layout(
        self,
        generation: GenerationRecord,
        options: ProcessExecutionOptions,
        mcp_manifest: tuple[RuntimeMcpTool, ...],
    ) -> PiGenerationLayout:
        self._validate_process_options(options)
        self._validate_mcp_manifest(mcp_manifest, options)
        root = self._generation_root(generation.binding_id)
        metadata_path = root / "generation.json"
        if metadata_path.exists():
            metadata = self._read_json(metadata_path)
        else:
            metadata = self._rebuild_missing_metadata(root, generation)

        self._require_matching_identity_fields(generation, metadata)
        artifact_session = metadata.get("provider_session_id")
        if artifact_session is not None and not isinstance(artifact_session, str):
            raise ProviderAdapterError("pi_generation_artifact_invalid", fatal_generation=True)
        if (
            artifact_session is not None
            and generation.provider_session_id is not None
            and artifact_session != generation.provider_session_id
        ):
            raise ProviderAdapterError("pi_artifact_session_conflict", fatal_generation=True)

        # Authenticate canonical project_rules + tool_policy + identity_hash.
        project_rules = self._canonical_project_rules(root, metadata)
        tool_policy, policy_json = self._canonical_tool_policy(root, metadata)
        expected_rules_digest = project_rules_identity_digest(project_rules)
        expected_policy_digest = tool_policy_identity_digest(tool_policy)
        if (
            generation_identity_parts(
                runtime_kind=generation.runtime_kind,
                bootstrap_fingerprint=generation.bootstrap_fingerprint,
                system_instructions_digest=generation.system_instructions_sha256,
                project_rules_digest=expected_rules_digest,
                tool_policy_digest=expected_policy_digest,
            )
            != generation.identity_hash
        ):
            raise ProviderAdapterError("pi_artifact_identity_mismatch", fatal_generation=True)
        if metadata.get("tool_policy_sha256") != expected_policy_digest:
            raise ProviderAdapterError("pi_artifact_identity_mismatch", fatal_generation=True)
        stored_rules_digest = metadata.get("project_rules_sha256")
        if (expected_rules_digest is None and stored_rules_digest is not None) or (
            expected_rules_digest is not None and stored_rules_digest != expected_rules_digest
        ):
            raise ProviderAdapterError("pi_artifact_identity_mismatch", fatal_generation=True)

        # Authenticate system_prompt.md against durable hashes.
        system_prompt_path = root / "system_prompt.md"
        if self._is_link_or_reparse(system_prompt_path):
            raise ProviderAdapterError("pi_security_artifact_invalid", fatal_generation=True)
        try:
            prompt_bytes = system_prompt_path.read_bytes()
            prompt_text = prompt_bytes.decode("utf-8", errors="strict")
            extracted = _extract_pi_system_instructions(
                prompt_text, project_rules=project_rules
            )
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ProviderAdapterError("pi_system_prompt_invalid", fatal_generation=True) from exc
        if (
            hashlib.sha256(prompt_bytes).hexdigest() != metadata.get("system_prompt_sha256")
            or hashlib.sha256(extracted.encode("utf-8")).hexdigest()
            != generation.system_instructions_sha256
        ):
            raise ProviderAdapterError("pi_system_prompt_invalid", fatal_generation=True)

        self._ensure_directories(root)

        # Self-heal permissions.json from authenticated control/tool_policy.json.
        permissions_path = root / "permissions.json"
        self._heal_permissions_file(permissions_path, policy_json)

        # Backfill provider_session_id if SQLite already has it.
        if artifact_session is None and generation.provider_session_id is not None:
            metadata["provider_session_id"] = generation.provider_session_id
            self._atomic_write_json(metadata_path, metadata)

        # Resolve strict resume session_file if generation is already activated.
        session_file = self._resolve_session_file(root, metadata, generation)

        # Materialize isolated generation-private MCP config.
        mcp_config = self._expected_mcp_config(generation.binding_id, mcp_manifest)
        mcp_config_bytes = json.dumps(
            mcp_config, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        mcp_config_path = root / "mcp_config.json"
        self._atomic_write_bytes(mcp_config_path, mcp_config_bytes)
        mcp_config_sha256 = hashlib.sha256(mcp_config_bytes).hexdigest()

        # Verify mailbox identity.
        EphemeralMailbox(
            root / "mailbox",
            binding_id=generation.binding_id,
            generation_id=str(metadata["generation_id"]),
            ttl_seconds=self.mailbox_ttl_seconds,
        )

        return PiGenerationLayout(
            binding_id=generation.binding_id,
            generation_id=str(metadata["generation_id"]),
            root=root,
            work_dir=self._process_work_dir(root, tool_policy),
            sessions_dir=root / "sessions",
            mailbox_root=root / "mailbox",
            system_prompt_path=system_prompt_path,
            system_prompt_sha256=str(metadata["system_prompt_sha256"]),
            permissions_path=permissions_path,
            active_turn_ro_roots_path=root / "active_turn_ro_roots.json",
            mcp_config_path=mcp_config_path,
            mcp_log_path=root / "mcp.log",
            mcp_config_sha256=mcp_config_sha256,
            tool_policy=tool_policy,
            tool_policy_sha256=expected_policy_digest or "",
            provider_session_id=metadata.get("provider_session_id"),
            session_file=session_file,
            execution_options=options,
            mcp_tool_names=tuple(tool.name for tool in mcp_manifest),
        )

    def _rebuild_missing_metadata(
        self,
        root: Path,
        generation: GenerationRecord,
    ) -> dict[str, object]:
        # Pi ALWAYS requires durable control/tool_policy.json; missing/corrupt
        # fails closed so recovery can never synthesize a wide policy.
        raw_policy = CanonicalControlStore(root).read_canonical_if_present(
            TOOL_POLICY_CANONICAL_NAME
        )
        if raw_policy is None:
            raise ProviderAdapterError("pi_tool_policy_missing", fatal_generation=True)
        tool_policy = self._parse_canonical_tool_policy(raw_policy)
        policy_digest = tool_policy_identity_digest(tool_policy)
        assert policy_digest is not None

        project_rules = CanonicalControlStore(root).read_canonical_if_present(
            PROJECT_RULES_ARTIFACT.canonical_name
        )
        rules_digest = project_rules_identity_digest(project_rules)

        system_prompt_path = root / "system_prompt.md"
        if self._is_link_or_reparse(system_prompt_path):
            raise ProviderAdapterError("pi_security_artifact_invalid", fatal_generation=True)
        try:
            prompt_bytes = system_prompt_path.read_bytes()
            prompt_text = prompt_bytes.decode("utf-8", errors="strict")
            extracted = _extract_pi_system_instructions(
                prompt_text, project_rules=project_rules
            )
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ProviderAdapterError(
                "pi_generation_artifact_missing", fatal_generation=True
            ) from exc
        if (
            hashlib.sha256(extracted.encode("utf-8")).hexdigest()
            != generation.system_instructions_sha256
        ):
            raise ProviderAdapterError("pi_system_prompt_invalid", fatal_generation=True)
        if (
            generation_identity_parts(
                runtime_kind=generation.runtime_kind,
                bootstrap_fingerprint=generation.bootstrap_fingerprint,
                system_instructions_digest=generation.system_instructions_sha256,
                project_rules_digest=rules_digest,
                tool_policy_digest=policy_digest,
            )
            != generation.identity_hash
        ):
            raise ProviderAdapterError("pi_artifact_identity_mismatch", fatal_generation=True)

        recovered_session_file = self._discover_session_file(
            root / "sessions", generation.provider_session_id
        )
        metadata: dict[str, object] = {
            "schema_version": "v2",
            "binding_id": generation.binding_id,
            "runtime_kind": generation.runtime_kind,
            "bootstrap_fingerprint": generation.bootstrap_fingerprint,
            "system_instructions_sha256": generation.system_instructions_sha256,
            "generation_id": self._generation_id(
                generation.binding_id, generation.identity_hash
            ),
            "identity_hash": generation.identity_hash,
            "system_prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
            "project_rules_present": project_rules is not None,
            "tool_policy_present": True,
            "tool_policy_sha256": policy_digest,
            "provider_session_id": generation.provider_session_id,
            "session_file": str(recovered_session_file) if recovered_session_file else None,
        }
        if rules_digest is not None:
            metadata["project_rules_sha256"] = rules_digest
        self._atomic_write_json(root / "generation.json", metadata)
        return metadata

    def _heal_permissions_file(self, permissions_path: Path, canonical_policy_json: str) -> None:
        expected_bytes = canonical_policy_json.encode("utf-8")
        if self._is_link_or_reparse(permissions_path):
            try:
                if permissions_path.is_dir():
                    os.rmdir(permissions_path)
                else:
                    permissions_path.unlink()
            except OSError as exc:
                raise ProviderAdapterError(
                    "pi_permissions_artifact_invalid", fatal_generation=True
                ) from exc
        elif permissions_path.exists():
            if not permissions_path.is_file():
                raise ProviderAdapterError(
                    "pi_permissions_artifact_invalid", fatal_generation=True
                )
            try:
                if permissions_path.read_bytes() == expected_bytes:
                    return
            except OSError:
                pass
        self._atomic_write_bytes(permissions_path, expected_bytes)
        if self._is_link_or_reparse(permissions_path) or not permissions_path.is_file():
            raise ProviderAdapterError("pi_permissions_artifact_invalid", fatal_generation=True)
        if permissions_path.read_bytes() != expected_bytes:
            raise ProviderAdapterError("pi_permissions_artifact_invalid", fatal_generation=True)

    def _resolve_session_file(
        self,
        root: Path,
        metadata: dict[str, object],
        generation: GenerationRecord,
    ) -> Path | None:
        raw_session_file = metadata.get("session_file")
        if isinstance(raw_session_file, str) and raw_session_file:
            candidate = Path(raw_session_file).resolve()
            sessions_dir = (root / "sessions").resolve()
            if (
                candidate.parent != sessions_dir
                or self._is_link_or_reparse(candidate)
                or not candidate.is_file()
            ):
                raise ProviderAdapterError("pi_session_file_missing", fatal_generation=True)
            return candidate
        if generation.provider_session_id is not None and generation.status == "active":
            discovered = self._discover_session_file(
                root / "sessions", generation.provider_session_id
            )
            if discovered is not None:
                metadata["session_file"] = str(discovered)
                self._atomic_write_json(root / "generation.json", metadata)
                return discovered
            # An activated generation that lost its session file cannot silently
            # fork a fresh empty Pi session.
            raise ProviderAdapterError("pi_session_file_missing", fatal_generation=True)
        return None

    @staticmethod
    def _discover_session_file(sessions_dir: Path, session_id: str | None) -> Path | None:
        if not session_id or not sessions_dir.is_dir():
            return None
        for candidate in sorted(sessions_dir.glob("*.jsonl")):
            try:
                first_line = candidate.read_text(encoding="utf-8").splitlines()[0]
                header = json.loads(first_line)
                if isinstance(header, dict) and header.get("id") == session_id:
                    return candidate.resolve()
            except Exception:
                continue
        return None

    def _expected_mcp_config(
        self,
        binding_id: str,
        mcp_manifest: tuple[RuntimeMcpTool, ...],
    ) -> dict[str, object]:
        # Exact Pi createMcpExtension loadConfig return structure.
        tool_exposure = {
            tool.name: "direct"
            for tool in mcp_manifest
            if tool.eager
        }
        return {
            "servers": [
                {
                    "name": MCP_SERVER_NAME,
                    "source": "exocore-runtime",
                    "scope": "extension",
                    "config": {
                        "type": "stdio",
                        "command": self.memory_mcp_python,
                        "args": [
                            "-m",
                            "engines.mcp.servers.memory.server",
                            "--runtime-binding-id",
                            binding_id,
                        ],
                        "cwd": str(self.memory_mcp_root),
                        "env": {"PYTHONPATH": str(self.memory_mcp_root)},
                        "enabled": True,
                        "exposure": "deferred",
                        "toolExposure": tool_exposure,
                        "timeout": 30,
                        "description": "ExoCore memory and domain tools",
                    },
                }
            ],
            "autoEnableCodemode": False,
            "errors": [],
        }

    def _process_work_dir(self, root: Path, tool_policy: RuntimeToolPolicy) -> Path:
        """Standard Pi ALWAYS runs in generation-private workspace; g045 may use work_dir."""

        if tool_policy.agent_type == "standard":
            return root / "workspace"
        return self.work_dir or root / "workspace"

    @staticmethod
    def _parse_canonical_tool_policy(raw: str) -> RuntimeToolPolicy:
        try:
            parsed = json.loads(raw)
            policy = RuntimeToolPolicy.model_validate(parsed)
        except Exception as exc:
            raise ProviderAdapterError("pi_tool_policy_invalid", fatal_generation=True) from exc
        if raw != tool_policy_canonical_json(policy):
            raise ProviderAdapterError("pi_tool_policy_invalid", fatal_generation=True)
        return policy

    def _canonical_tool_policy(
        self,
        root: Path,
        metadata: dict[str, object],
    ) -> tuple[RuntimeToolPolicy, str]:
        if metadata.get("tool_policy_present") is not True:
            raise ProviderAdapterError("pi_tool_policy_required", fatal_generation=True)
        raw = CanonicalControlStore(root).read_canonical(TOOL_POLICY_CANONICAL_NAME)
        policy = self._parse_canonical_tool_policy(raw)
        return policy, raw

    @staticmethod
    def _canonical_project_rules(
        root: Path,
        metadata: dict[str, object],
    ) -> str | None:
        if metadata.get("project_rules_present") is not True:
            return None
        return CanonicalControlStore(root).read_canonical(
            PROJECT_RULES_ARTIFACT.canonical_name
        )

    def _require_matching_identity_fields(
        self,
        generation: GenerationRecord,
        metadata: dict[str, object],
    ) -> None:
        expected = {
            "schema_version": "v2",
            "binding_id": generation.binding_id,
            "runtime_kind": "pi",
            "bootstrap_fingerprint": generation.bootstrap_fingerprint,
            "system_instructions_sha256": generation.system_instructions_sha256,
            "generation_id": self._generation_id(
                generation.binding_id, generation.identity_hash
            ),
            "identity_hash": generation.identity_hash,
        }
        if any(metadata.get(key) != value for key, value in expected.items()):
            raise ProviderAdapterError("pi_artifact_identity_mismatch", fatal_generation=True)

    @staticmethod
    def _validate_process_options(options: ProcessExecutionOptions) -> None:
        if (
            options.security_policy_revision != SECURITY_POLICY_REVISION
            or options.launch_environment_revision != LAUNCH_ENVIRONMENT_REVISION
            or options.profile_mode != "generation_private"
            or not options.sandbox
        ):
            raise ProviderAdapterError("pi_process_options_unsupported")

    def _validate_mcp_manifest(
        self,
        mcp_manifest: tuple[RuntimeMcpTool, ...],
        options: ProcessExecutionOptions,
    ) -> None:
        if (
            options.mcp_manifest_sha256 is None
            or options.mcp_manifest_sha256 != runtime_mcp_manifest_sha256(mcp_manifest)
        ):
            raise ProviderAdapterError("pi_mcp_manifest_mismatch")
        idle = self.supervisor.config.idle_timeout_seconds
        hard = self.supervisor.config.hard_timeout_seconds
        if idle > hard or any(
            tool.max_call_seconds is not None and tool.max_call_seconds >= idle
            for tool in mcp_manifest
        ):
            raise ProviderAdapterError("pi_mcp_tool_timeout_invalid")

    def _ensure_directories(self, root: Path) -> None:
        for directory in (
            root,
            root / "workspace",
            root / "sessions",
            root / "mailbox",
        ):
            if self._is_link_or_reparse(directory):
                raise ProviderAdapterError("pi_security_artifact_invalid", fatal_generation=True)
            directory.mkdir(parents=True, exist_ok=True)
        CanonicalControlStore(root).prepare()

    def _replace_active_turn_ro_roots(
        self,
        root: Path,
        *,
        request_id: str,
        turn_attachments: str | None = None,
    ) -> None:
        """Atomically write a fresh request-scoped roots snapshot from an empty base."""

        path = root / "active_turn_ro_roots.json"
        payload: dict[str, str] = {"request_id": request_id}
        if turn_attachments is not None:
            payload["turn_attachments"] = turn_attachments
        self._atomic_write_json(path, payload)

    def _attach_turn_inspection_root(
        self,
        root: Path,
        *,
        request_id: str,
        turn_inspections: str,
    ) -> None:
        """Add ``turn_inspections`` strictly onto the same active request's snapshot."""

        path = root / "active_turn_ro_roots.json"
        payload: dict[str, str] = {"request_id": request_id}
        if path.is_file() and not self._is_link_or_reparse(path):
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if (
                    isinstance(loaded, dict)
                    and loaded.get("request_id") == request_id
                    and isinstance(loaded.get("turn_attachments"), str)
                    and loaded["turn_attachments"]
                ):
                    payload["turn_attachments"] = loaded["turn_attachments"]
            except Exception:
                pass
        payload["turn_inspections"] = turn_inspections
        self._atomic_write_json(path, payload)

    def _clear_active_turn_ro_roots(self, root: Path) -> None:
        """Remove or immediately invalidate ``active_turn_ro_roots.json``."""

        path = root / "active_turn_ro_roots.json"
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            _LOGGER.warning(
                "Pi active_turn_ro_roots unlink failed (%s); overwriting empty snapshot",
                type(exc).__name__,
            )
            try:
                self._atomic_write_json(path, {})
            except OSError as overwrite_exc:
                _LOGGER.warning(
                    "Pi active_turn_ro_roots invalidation write also failed (%s)",
                    type(overwrite_exc).__name__,
                )

    def _update_provider_session(
        self,
        binding_id: str,
        provider_session_id: str,
        *,
        session_file: Path | None = None,
    ) -> None:
        root = self._generation_root(binding_id)
        metadata_path = root / "generation.json"
        metadata = self._read_json(metadata_path)
        existing = metadata.get("provider_session_id")
        if existing is not None and existing != provider_session_id:
            raise ProviderAdapterError("resume_identity_mismatch")
        metadata["provider_session_id"] = provider_session_id
        if session_file is not None:
            metadata["session_file"] = str(session_file)
        self._atomic_write_json(metadata_path, metadata)

    def _persist_session_file(self, binding_id: str, session_file: Path) -> None:
        root = self._generation_root(binding_id)
        metadata_path = root / "generation.json"
        if not metadata_path.is_file():
            return
        metadata = self._read_json(metadata_path)
        metadata["session_file"] = str(session_file)
        self._atomic_write_json(metadata_path, metadata)

    def _mailbox(self, binding_id: str) -> EphemeralMailbox:
        root = self._generation_root(binding_id)
        metadata = self._read_json(root / "generation.json")
        generation_id = metadata.get("generation_id")
        if not isinstance(generation_id, str):
            raise ProviderAdapterError("pi_generation_artifact_invalid", fatal_generation=True)
        return EphemeralMailbox(
            root / "mailbox",
            binding_id=binding_id,
            generation_id=generation_id,
            ttl_seconds=self.mailbox_ttl_seconds,
        )

    def _cleanup_stale_turn_state(self) -> None:
        # Clear any stale active_turn_ro_roots snapshots from prior runs/crashes
        # before any generation can serve a new turn (F-02).
        for stale_roots in self.data_root.glob("*/active_turn_ro_roots.json"):
            self._clear_active_turn_ro_roots(stale_roots.parent)
        for metadata_path in self.data_root.glob("*/generation.json"):
            self._clear_active_turn_ro_roots(metadata_path.parent)
            metadata = self._read_json(metadata_path)
            binding_id = metadata.get("binding_id")
            generation_id = metadata.get("generation_id")
            if not isinstance(binding_id, str) or not isinstance(generation_id, str):
                raise ProviderAdapterError("pi_generation_artifact_invalid", fatal_generation=True)
            mailbox_root = metadata_path.parent / "mailbox"
            try:
                mailbox = EphemeralMailbox(
                    mailbox_root,
                    binding_id=binding_id,
                    generation_id=generation_id,
                    ttl_seconds=self.mailbox_ttl_seconds,
                )
            except ProviderAdapterError:
                EphemeralMailbox.cleanup_payload_files(mailbox_root)
                raise
            mailbox.cleanup_request()

    def _generation_root(self, binding_id: str) -> Path:
        compact = binding_id.replace("-", "")
        if not compact.isalnum():
            raise ProviderAdapterError("pi_binding_id_invalid", fatal_generation=True)
        candidate = self.data_root / compact.lower()
        if self._is_link_or_reparse(candidate):
            raise ProviderAdapterError("pi_data_root_escape", fatal_generation=True)
        root = candidate.resolve()
        if root.parent != self.data_root:
            raise ProviderAdapterError("pi_data_root_escape", fatal_generation=True)
        return root

    @staticmethod
    def _is_link_or_reparse(path: Path) -> bool:
        if path.is_symlink():
            return True
        try:
            attributes = path.lstat().st_file_attributes
        except (AttributeError, FileNotFoundError):
            return False
        return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)

    @staticmethod
    def _generation_id(binding_id: str, identity_hash: str) -> str:
        return hashlib.sha256(f"{binding_id}:{identity_hash}".encode("utf-8")).hexdigest()

    @staticmethod
    def _read_json(path: Path) -> dict[str, object]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderAdapterError("pi_generation_artifact_invalid", fatal_generation=True) from exc
        if not isinstance(payload, dict):
            raise ProviderAdapterError("pi_generation_artifact_invalid", fatal_generation=True)
        return payload

    @staticmethod
    def _atomic_write_json(path: Path, payload: object) -> None:
        PiAdapter._atomic_write_bytes(
            path,
            json.dumps(
                payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8"),
        )

    @staticmethod
    def _atomic_write_text(path: Path, content: str) -> None:
        PiAdapter._atomic_write_bytes(path, content.encode("utf-8"))

    @staticmethod
    def _atomic_write_bytes(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()
