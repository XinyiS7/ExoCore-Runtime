"""Official AGY process supervision with isolated argv, environment, and cleanup.

更改指南（Change Guide）
---------------------

- **失败原始留痕**：turn失败记录保存在provider数据目录同级diagnostics/antigravity，
  按binding/request关联，仅最后记录与result；凭据脱敏但仍属于私密会话数据。
  retire不清理该目录；不进入wire或模型上下文，磁盘错误只显式告警不改终局。
- **模型目录是进程级缓存**：`agy models` 本身是实时拉取，但 supervisor 在进程启动时
  拓一次 `available_model_slugs` 并一直复用。AGY 侧新增 / 恢复模型（例如
  `gemini-4-argon`）后，未重启的 Runtime 会在 spawn 之前把每个请求拒为
  `frozen_execution_unavailable`（fail-closed，不降级）。此时**重启 Runtime**，
  不要再去改 ExoCore 白名单——白名单早已就位。另一种同症状成因是订阅账户回落
  导致目录变短，先用默认 profile 跑 `agy models` 做对照。
- **档位只在 slug 里**：`--model <base>-<low|medium|high>` 由 `capabilities.py` 决定，
  spawn 不再传 `--effort`（`gemini-4-argon-low` 会硬拒该 flag）。
- **新模型接入顺序**：ExoCore `provider_profiles.py` → `EndpointProvisioningService.update(endpoint)`
  触发 `apply_profile` → 重启 Runtime 刷新目录。
- **GitHub CLI 凭据桥接**：Runtime 启动时从宿主 `gh auth token` 读取一次现有登录态，
  再以 `GH_TOKEN` 注入隔离后的 AGY 子进程；不得持久化或记录 token。宿主未登录时只告警，
  不阻断 provider 启动；登录态变化后需重启 Runtime。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import threading
import time

from exocore_runtime.contracts import (
    ProcessExecutionOptions,
    ProviderEvent,
    ProviderGeneration,
)
from exocore_runtime.errors import ProviderAdapterError
from exocore_runtime.providers.antigravity.diagnostics import FailureDiagnostics
from exocore_runtime.providers.antigravity.mcp_policy import MCP_SERVER_NAME
from exocore_runtime.providers.background import (
    BACKGROUND_MCP_SERVER_NAME,
    BackgroundPolicy,
    redirect_temporary_files,
)
from exocore_runtime.providers.antigravity.ndjson import (
    AgyTurnNormalizer,
    parse_init,
    parse_line,
)


_FORBIDDEN_AUTH_ENV = frozenset(
    {
        "GOOGLE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "VERTEX_API_KEY",
    }
)
_VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_LOGGER = logging.getLogger(__name__)
# Init failures after which a stale ``agy models`` cache may be the real cause:
# AGY withdraws models server-side while a long-lived Runtime keeps its
# first-preflight snapshot.
_INIT_FAILURE_CODES = frozenset({"agy_init_stderr", "agy_init_eof"})
_STDERR_LOG_LIMIT = 300
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_GATEWAY_CRASH_JOB_HANDLE: int | None = None
_GATEWAY_CRASH_JOB_LOCK = threading.Lock()

# The ``/quota`` preflight probe is the only preflight step with a known
# transient cold-start failure mode (first probe stalls on token refresh /
# warm-up until the bounded timeout). Retries stay bounded and fixed-backoff so
# a real outage still fails closed with the same error code.
QUOTA_PREFLIGHT_ATTEMPTS = 3
QUOTA_PREFLIGHT_BACKOFF_SECONDS = 2.0


def _tool_step(parsed: object) -> dict | None:
    """One parsed AGY tool step, or None for any other NDJSON record."""

    if not isinstance(parsed, dict) or parsed.get("event") != "step_update":
        return None
    step = parsed.get("step_update")
    if not isinstance(step, dict) or step.get("step_type") != "tool":
        return None
    return step


class _FrameOversize:
    """Queue marker: one line overran ``max_frame_bytes`` and was never read.

    It is a distinct object so it can never be mistaken for the ``None`` EOF
    marker, and the stream that produced it sends nothing after it.
    """

    __slots__ = ()


_FRAME_OVERSIZE = _FrameOversize()
QueueItem = tuple[str, bytes | _FrameOversize | None]


def _stderr_excerpt(line: bytes | None, secret_values: tuple[str, ...] = ()) -> str:
    """A bounded, credential-redacted stderr excerpt for the terminal log."""

    excerpt = (line or b"").decode("utf-8", errors="replace").strip()
    for secret in secret_values:
        if secret:
            excerpt = excerpt.replace(secret, "[REDACTED]")
    return excerpt[:_STDERR_LOG_LIMIT]


def _log_init_stderr(
    line: bytes | None,
    secret_values: tuple[str, ...] = (),
) -> None:
    """Keep a bounded, credential-redacted init stderr excerpt for diagnosis."""

    _LOGGER.warning("[agy-init] stderr: %s", _stderr_excerpt(line, secret_values))


def _resolve_github_token() -> str | None:
    """Read the host GitHub CLI credential once, before AGY profile isolation."""

    executable = shutil.which("gh")
    if executable is None:
        _LOGGER.warning("GitHub CLI unavailable; AGY children will not receive GH_TOKEN")
        return None
    try:
        completed = subprocess.run(
            [executable, "auth", "token", "--hostname", "github.com"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _LOGGER.warning(
            "GitHub CLI token lookup failed (%s); AGY children will not receive GH_TOKEN",
            type(exc).__name__,
        )
        return None
    token_lines = completed.stdout.strip().splitlines()
    if completed.returncode != 0 or len(token_lines) != 1 or not token_lines[0]:
        _LOGGER.warning(
            "GitHub CLI is not authenticated; AGY children will not receive GH_TOKEN"
        )
        return None
    return token_lines[0]


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


@dataclass(frozen=True)
class AgyProcessConfig:
    command_prefix: tuple[str, ...]
    init_timeout_seconds: float = 15.0
    idle_timeout_seconds: float = 300.0
    hard_timeout_seconds: float = 1800.0
    close_timeout_seconds: float = 5.0
    result_settle_seconds: float = 0.1
    # One NDJSON line may carry a whole tool output; asyncio's 64 KiB default
    # would turn a large frame into a fake EOF.
    max_frame_bytes: int = 16 * 1024 * 1024
    require_official_executable: bool = True
    environment_overrides: Mapping[str, str] = field(default_factory=dict, repr=False)
    diagnostic_secret_values: tuple[str, ...] = field(default=(), repr=False)
    github_token: str | None = field(default=None, repr=False)

    @classmethod
    def official(cls, executable: str | None = None, **kwargs) -> "AgyProcessConfig":
        resolved = shutil.which(executable or "agy")
        if resolved is None:
            raise ProviderAdapterError("agy_executable_missing", fatal_generation=True)
        return cls(
            command_prefix=(str(Path(resolved).resolve()),),
            github_token=_resolve_github_token(),
            **kwargs,
        )


@dataclass(frozen=True)
class GenerationLayout:
    binding_id: str
    root: Path
    profile: Path
    # AGY process cwd: the generation-private staging workspace by default, or
    # a configured external directory outside the generation root.
    work_dir: Path
    agent_name: str
    provider_session_id: str | None
    execution_options: ProcessExecutionOptions
    mcp_tool_names: tuple[str, ...] = ()
    background: BackgroundPolicy | None = None


@dataclass
class _ProcessSession:
    layout: GenerationLayout
    process: asyncio.subprocess.Process
    queue: asyncio.Queue[QueueItem]
    reader_tasks: tuple[asyncio.Task[None], asyncio.Task[None]]
    provider_session_id: str
    job_handle: int | None = None
    current_request_id: str | None = None
    # A failed exact-request disposal poisons the session: it may still hold a
    # stale claim and a live process tree, so reuse must force-dispose it
    # instead of silently handing it to the next request.
    poisoned: bool = False


class AgyProcessSupervisor:
    def __init__(self, config: AgyProcessConfig) -> None:
        if not config.command_prefix:
            raise ValueError("AGY command prefix is required")
        self.config = config
        self._ensure_gateway_crash_job()
        self._sessions: dict[str, _ProcessSession] = {}
        self._binding_locks: dict[str, asyncio.Lock] = {}
        self._binding_locks_guard = asyncio.Lock()
        self._preflight_lock = asyncio.Lock()
        self._preflight_complete = False
        # Request-scoped physical proofs. The adapter is the only consumer:
        # process candidates feed adapter certification, abandoned proofs
        # feed the explicit cancel classification. Entries are released by
        # ``discard_request_proofs`` after the Runtime durable ack.
        self._result_candidates: dict[tuple[str, str], ProviderEvent] = {}
        self._abandoned: dict[tuple[str, str], str] = {}
        # Exact-request abandoned-owner cleanups whose immutable proof is still
        # being generated. An explicit cancel for the same request joins this
        # settlement instead of classifying a half-built disposal state
        # (RT-RACE-1); entries follow the proof lifecycle.
        self._abandonment_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self.quota_snapshot: dict[str, int] | None = None
        self.available_model_slugs: frozenset[str] = frozenset()

    async def ensure(self, layout: GenerationLayout) -> ProviderGeneration:
        lock = await self._binding_lock(layout.binding_id)
        async with lock:
            self._validate_account_default(layout.profile)
            current = self._sessions.get(layout.binding_id)
            if (
                current is not None
                and current.process.returncode is None
                and not current.poisoned
            ):
                if current.layout.execution_options == layout.execution_options:
                    if (
                        layout.provider_session_id is not None
                        and current.provider_session_id != layout.provider_session_id
                    ):
                        raise ProviderAdapterError("resume_identity_mismatch")
                    return ProviderGeneration(
                        provider_session_id=current.provider_session_id,
                        observed_model=layout.execution_options.provider_model_slug,
                        observed_effort=layout.execution_options.effort,
                    )
                await self._dispose_session(current, force=True)
                self._sessions.pop(layout.binding_id, None)
            elif current is not None:
                await self._dispose_session(current, force=True)
                self._sessions.pop(layout.binding_id, None)
            await self._preflight(layout.profile, layout.work_dir)
            if layout.execution_options.provider_model_slug not in self.available_model_slugs:
                raise ProviderAdapterError("frozen_execution_unavailable")
            try:
                session = await self._spawn(layout)
            except ProviderAdapterError as exc:
                # ``_spawn`` has already disposed the failed process. Only a
                # confirmed withdrawal replaces the init error; the resume
                # wrapper below never sees it.
                if exc.code in _INIT_FAILURE_CODES and await self._model_withdrawn(layout):
                    raise ProviderAdapterError("frozen_execution_unavailable") from exc
                if (
                    layout.provider_session_id is not None
                    and exc.code
                    not in {"resume_identity_mismatch", "agy_model_mismatch"}
                ):
                    raise ProviderAdapterError("provider_session_unavailable") from exc
                raise
            self._sessions[layout.binding_id] = session
            return ProviderGeneration(
                provider_session_id=session.provider_session_id,
                observed_model=layout.execution_options.provider_model_slug,
                observed_effort=layout.execution_options.effort,
            )

    async def stream_turn(
        self,
        binding_id: str,
        request_id: str,
        stdin_line: bytes,
        capture_tool_result: (
            Callable[[str, str, dict, str], Awaitable[dict | None]] | None
        ) = None,
    ) -> AsyncIterator[ProviderEvent]:
        session, stdin = await self._begin_request(binding_id, request_id, stdin_line)
        background = session.layout.background
        normalizer = AgyTurnNormalizer(
            session.provider_session_id,
            session.layout.mcp_tool_names,
            BACKGROUND_MCP_SERVER_NAME if background is not None else MCP_SERVER_NAME,
        )
        diagnostics = FailureDiagnostics(
            session.layout, request_id,
            {**os.environ, **self.config.environment_overrides},
            provider_session_id=session.provider_session_id,
            secret_values=(
                *self.config.diagnostic_secret_values,
                self.config.github_token or "",
            ),
            body_free=background is not None,
        )
        pending_captures: dict[int, dict] = {}
        try:
            try:
                await stdin.drain()
            except (BrokenPipeError, ConnectionError) as exc:
                raise ProviderAdapterError(
                    "agy_stdin_write_failed",
                    terminal_status="indeterminate",
                ) from exc
            started = time.monotonic()
            while True:
                timeout, timeout_code = self._turn_wait_budget(
                    elapsed=time.monotonic() - started,
                    idle_timeout=self.config.idle_timeout_seconds,
                    hard_timeout=self.config.hard_timeout_seconds,
                )
                tag, line = await self._next_item(session, timeout, timeout_code)
                self._reject_oversize(tag, line, diagnostics)
                diagnostics.observe(tag, line)
                if tag == "stderr":
                    # Diagnostic only: AGY prints retries and warnings here
                    # while the turn goes on, so the stream decides the turn.
                    self._record_turn_stderr(line, diagnostics)
                    continue
                if line is None:
                    raise ProviderAdapterError("agy_unexpected_eof", terminal_status="indeterminate")
                parsed = parse_line(line)
                if parsed.get("event") == "result":
                    diagnostics.mark_result()
                events = normalizer.consume(parsed)
                if capture_tool_result is not None:
                    step = _tool_step(parsed)
                    if step is not None:
                        # Mid-turn only the tool call itself is remembered;
                        # the capture runs once at the end of the turn, when
                        # every step output file is complete (no mid-turn
                        # write race and no partial reads).
                        step_index = step.get("step_index")
                        if isinstance(step_index, int) and step_index >= 0:
                            pending_captures[step_index] = step
                if normalizer.result_seen:
                    await self._assert_quiet_after_result(session, diagnostics)
                    if capture_tool_result is not None and pending_captures:
                        for pending_step in pending_captures.values():
                            payload = await capture_tool_result(
                                binding_id,
                                request_id,
                                pending_step,
                                session.provider_session_id,
                            )
                            if payload is not None:
                                # The snapshot exists before this event can
                                # be journaled, and every artifact event is
                                # emitted before the terminal frame.
                                yield ProviderEvent(
                                    event_type="artifact", payload=payload
                                )
                        pending_captures.clear()
                    terminals = [
                        event for event in events if event.event_type in {"done", "error"}
                    ]
                    if len(terminals) != 1:
                        raise ProviderAdapterError(
                            "agy_terminal_missing",
                            terminal_status="indeterminate",
                        )
                    if terminals[0].event_type == "error":
                        diagnostics.persist(
                            terminals[0].payload["code"], normalizer.unrecognized_steps
                        )
                    elif normalizer.unrecognized_steps or diagnostics.stderr_seen:
                        diagnostics.persist("agy_info", normalizer.unrecognized_steps)
                    # Record the request-scoped process candidate before the
                    # claim is released: a cancel interleaving at that await
                    # must observe the candidate, not a fencable active claim.
                    self._result_candidates[(binding_id, request_id)] = terminals[0]
                    await self._release_claim(binding_id, session, request_id)
                    for event in events:
                        yield event
                    return
                for event in events:
                    yield event
        except asyncio.CancelledError as original_error:
            await self._finish_cancelled_stream_cleanup(binding_id, request_id, original_error)
            raise
        except ProviderAdapterError as original_error:
            diagnostics.persist(original_error.code, normalizer.unrecognized_steps)
            try:
                await self.close_binding(binding_id, force=True)
            except BaseException:
                original_error.add_note("process cleanup also failed")
            raise
        finally:
            current = self._sessions.get(binding_id)
            if current is not None and current.process.returncode is not None:
                current.current_request_id = None

    async def _begin_request(
        self,
        binding_id: str,
        request_id: str,
        stdin_line: bytes,
    ) -> tuple[_ProcessSession, asyncio.StreamWriter]:
        """Atomically claim the exact request and initiate the stdin write.

        The claim and the synchronous ``stdin.write`` share one per-binding
        critical section, so an explicit cancel can never fence request A and
        then observe a stale owner sending A afterwards: by the time it takes
        the lock, the request is either fully initiated (active disposal) or
        not claimed at all (prestart disposal). The follow-up ``drain`` is
        awaited outside the lock so a stuck pipe cannot block a cancel.
        """

        lock = await self._binding_lock(binding_id)
        async with lock:
            session = self._sessions.get(binding_id)
            if (
                session is None
                or session.process.returncode is not None
                or session.poisoned
            ):
                raise ProviderAdapterError(
                    "agy_process_not_ready",
                    terminal_status="indeterminate",
                    fatal_generation=True,
                )
            if session.current_request_id is not None:
                raise ProviderAdapterError("agy_generation_busy", terminal_status="indeterminate")
            self._reject_unsolicited_output(session)
            stdin = session.process.stdin
            if stdin is None:
                raise ProviderAdapterError("agy_stdin_unavailable", terminal_status="indeterminate")
            session.current_request_id = request_id
            try:
                stdin.write(stdin_line)
            except (BrokenPipeError, ConnectionError) as exc:
                session.current_request_id = None
                raise ProviderAdapterError(
                    "agy_stdin_write_failed",
                    terminal_status="indeterminate",
                ) from exc
            return session, stdin

    async def _release_claim(
        self,
        binding_id: str,
        session: _ProcessSession,
        request_id: str,
    ) -> None:
        lock = await self._binding_lock(binding_id)
        async with lock:
            if (
                self._sessions.get(binding_id) is session
                and session.current_request_id == request_id
            ):
                session.current_request_id = None

    async def dispose_request(self, binding_id: str, request_id: str) -> str:
        """Classify and force-dispose one exact request under the binding lock.

        Returns ``"active"`` when this instance's exact claim existed and the
        session was force-disposed, ``"prestart"`` when the generation process
        was idle (no claim) and was force-disposed, and ``"absent"`` when no
        exact disposal proof exists. The classification and the disposal are
        one critical section, so a lock-free ``current_request_id`` snapshot
        can never close a session that meanwhile belongs to another request.
        """

        lock = await self._binding_lock(binding_id)
        async with lock:
            session = self._sessions.get(binding_id)
            if session is None:
                return "absent"
            if session.process.returncode is not None:
                if self._sessions.get(binding_id) is session:
                    self._sessions.pop(binding_id, None)
                return "absent"
            if session.current_request_id == request_id:
                await self._dispose_and_pop_locked(binding_id, session, force=True)
                return "active"
            if session.current_request_id is None:
                await self._dispose_and_pop_locked(binding_id, session, force=True)
                return "prestart"
            return "absent"

    def request_candidate(self, binding_id: str, request_id: str) -> ProviderEvent | None:
        """Return the process-level result candidate for one exact request."""

        return self._result_candidates.get((binding_id, request_id))

    def abandoned_proof(self, binding_id: str, request_id: str) -> str | None:
        """Return the abandoned-owner cleanup proof for one exact request."""

        return self._abandoned.get((binding_id, request_id))

    def discard_request_proofs(self, binding_id: str, request_id: str) -> None:
        """Local synchronous release of one request's proofs after durable ack."""

        self._result_candidates.pop((binding_id, request_id), None)
        self._abandoned.pop((binding_id, request_id), None)
        self._abandonment_tasks.pop((binding_id, request_id), None)

    def discard_binding_proofs(self, binding_id: str) -> None:
        """Drop every residual proof for one binding (retire/shutdown)."""

        for key in [key for key in self._result_candidates if key[0] == binding_id]:
            self._result_candidates.pop(key, None)
        for key in [key for key in self._abandoned if key[0] == binding_id]:
            self._abandoned.pop(key, None)
        for key in [key for key in self._abandonment_tasks if key[0] == binding_id]:
            self._abandonment_tasks.pop(key, None)

    def _begin_abandonment(self, binding_id: str, request_id: str) -> asyncio.Task[None]:
        """Register one exact-request abandoned-owner cleanup before it runs.

        Registration is synchronous and request-scoped, so an explicit cancel
        arriving while the force-dispose is still in flight finds and joins
        exactly this settlement, and a second teardown for the same request
        reuses the task instead of starting a duplicate cleanup.
        """

        key = (binding_id, request_id)
        existing = self._abandonment_tasks.get(key)
        if existing is not None and not existing.done():
            return existing
        task = asyncio.create_task(self._abandon_request(binding_id, request_id))
        self._abandonment_tasks[key] = task
        return task

    async def settle_abandonment(self, binding_id: str, request_id: str) -> str | None:
        """Join the exact in-flight abandoned-owner cleanup, then read its proof.

        While that cleanup runs, this exact request has neither a session
        claim to classify nor a published receipt, so a classification taken
        here would be a guess. Joining the same settlement keeps a late
        explicit cancel on the abandonment's own disposal proof; a finished
        cleanup is a plain registry read.
        """

        key = (binding_id, request_id)
        task = self._abandonment_tasks.get(key)
        if task is not None and not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # A cancelled join of ours must propagate; a cancelled cleanup
                # itself is just an unfinished settlement with no proof.
                if task.cancelled():
                    return self._abandoned.get(key)
                raise
            except BaseException:
                # Success or failure is carried by the immutable proof
                # registry, never by this join.
                pass
        return self._abandoned.get(key)

    async def _finish_cancelled_stream_cleanup(
        self,
        binding_id: str,
        request_id: str,
        original_error: asyncio.CancelledError,
    ) -> None:
        if self.request_candidate(binding_id, request_id) is not None:
            # The exact request already crossed the strict process-result
            # boundary; its terminal fate belongs to adapter certification,
            # never to an abandoned kill.
            return
        cleanup = self._begin_abandonment(binding_id, request_id)
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        try:
            cleanup.result()
        except BaseException:
            original_error.add_note("cancelled stream process cleanup also failed")

    async def _abandon_request(self, binding_id: str, request_id: str) -> None:
        """Force-dispose exactly the abandoned owner's request; record proof.

        The success marker is written only after the exact force-dispose
        completed; a failed cleanup records an explicit failure marker so an
        explicit cancel can never mistake it for a disposal proof.
        """

        lock = await self._binding_lock(binding_id)
        async with lock:
            session = self._sessions.get(binding_id)
            if session is None or session.current_request_id != request_id:
                return
            try:
                await self._dispose_and_pop_locked(binding_id, session, force=True)
            except BaseException:
                self._abandoned[(binding_id, request_id)] = "cleanup_failed"
                raise
            self._abandoned[(binding_id, request_id)] = "disposed"

    async def close_binding(self, binding_id: str, *, force: bool) -> None:
        lock = await self._binding_lock(binding_id)
        async with lock:
            session = self._sessions.get(binding_id)
            if session is None:
                return
            await self._dispose_and_pop_locked(binding_id, session, force=force)

    async def _dispose_and_pop_locked(
        self,
        binding_id: str,
        session: _ProcessSession,
        *,
        force: bool,
    ) -> None:
        try:
            await self._dispose_session(session, force=force)
        except BaseException:
            session.poisoned = True
            if (
                session.process.returncode is not None
                and self._sessions.get(binding_id) is session
            ):
                self._sessions.pop(binding_id, None)
            raise
        if self._sessions.get(binding_id) is session:
            self._sessions.pop(binding_id, None)

    async def shutdown(self) -> None:
        in_flight = tuple(self._abandonment_tasks.values())
        if in_flight:
            await asyncio.gather(
                *(asyncio.shield(task) for task in in_flight),
                return_exceptions=True,
            )
        bindings = tuple(self._sessions)
        failures: list[BaseException] = []
        for binding_id in bindings:
            try:
                await self.close_binding(binding_id, force=False)
            except BaseException as exc:
                failures.append(exc)
        self._result_candidates.clear()
        self._abandoned.clear()
        self._abandonment_tasks.clear()
        if failures:
            raise ProviderAdapterError("agy_shutdown_cleanup_failed")

    async def _binding_lock(self, binding_id: str) -> asyncio.Lock:
        async with self._binding_locks_guard:
            return self._binding_locks.setdefault(binding_id, asyncio.Lock())

    async def _preflight(self, profile: Path, work_dir: Path) -> None:
        async with self._preflight_lock:
            if self._preflight_complete:
                return
            self._validate_executable()
            environment = self._isolated_environment(profile)
            version_stdout = await self._run_bounded(
                (*self.config.command_prefix, "--version"),
                environment,
                work_dir,
                "agy_version_failed",
            )
            try:
                version = version_stdout.decode("utf-8", errors="strict").strip()
            except UnicodeDecodeError as exc:
                raise ProviderAdapterError("agy_version_invalid", fatal_generation=True) from exc
            match = _VERSION_PATTERN.fullmatch(version)
            if match is None:
                raise ProviderAdapterError("agy_version_invalid", fatal_generation=True)
            major, minor, patch = (int(part) for part in match.groups())
            # Compatibility envelope: >=1.5.13,<1.7. The floor is set by the
            # 1.5.13 changelog: after an internal retry the result status is
            # SUCCESS, so any other status can be read as a failed turn
            # (XinyiS7/ExoCore#80). Earlier lines are rejected rather than
            # kept on a version-specific branch. Production fixtures cover
            # 1.2.4 plus 1.2.5 tool success/failure; CP5 additionally captured
            # 1.2.7 isolated-profile MCP/quota preflight evidence with zero model
            # turns. 1.3.0 carries its own capture
            # (tests/fixtures/agy_1_3_0_success.jsonl) plus a recorded
            # preflight, text-turn, tool-turn, tool-failure and resume-identity
            # replay against the official CLI. 1.4.x and 1.5.x were opened on
            # Alicia's live official-CLI upgrades (XinyiS7/ExoCore#64 and #104)
            # instead of new captures. 1.6.x was opened by XinyiS7/ExoCore#178
            # on zero-turn isolated-profile evidence, a changelog cross-check
            # and Alicia's live walkthrough, also without a new capture; it
            # needs the generation-profile sign-in marker written by the
            # adapter. Minor boundaries stay fail-closed: the next minor
            # (1.7.x) is rejected until it is verified again.
            if (major, minor, patch) < (1, 5, 13) or (major, minor) >= (1, 7):
                raise ProviderAdapterError("agy_version_unsupported", fatal_generation=True)
            models_stdout = await self._run_bounded(
                (*self.config.command_prefix, "models"),
                environment,
                work_dir,
                "agy_models_unavailable",
                allow_stderr=True,
            )
            self.available_model_slugs = self._parse_models(models_stdout)
            self.quota_snapshot = await self._probe_quota_snapshot(environment, work_dir)
            self._preflight_complete = True

    async def _model_withdrawn(self, layout: GenerationLayout) -> bool:
        """Re-read ``agy models`` after an init failure.

        True only when the refresh succeeds and the requested slug is gone. A
        failed refresh leaves the cache untouched so the caller keeps its
        original init error.
        """

        try:
            models_stdout = await self._run_bounded(
                (*self.config.command_prefix, "models"),
                self._isolated_environment(layout.profile),
                layout.work_dir,
                "agy_models_unavailable",
                allow_stderr=True,
            )
            slugs = self._parse_models(models_stdout)
        except ProviderAdapterError as exc:
            _LOGGER.warning("[agy-init] model refresh failed (%s)", exc.code)
            return False
        self.available_model_slugs = slugs
        return layout.execution_options.provider_model_slug not in slugs

    async def _probe_quota_snapshot(
        self, environment: dict[str, str], work_dir: Path
    ) -> dict[str, int]:
        """Run the ``/quota`` probe and parse it, with bounded retries.

        Only ``agy_auth_unavailable`` is absorbed: it covers the probe's own
        transient failures (bounded timeout, non-zero exit, stderr, and
        payload-shape problems), and a cold CLI can fail the first attempt
        transiently. Codes that mean something else propagate immediately:
        ``agy_quota_not_zero_turn`` (deliberate drift detection in
        ``_parse_quota``) and ``agy_preflight_cleanup_failed`` (bounded-run
        cleanup). Exhausting the attempts re-raises the same code, so
        fail-closed behaviour is unchanged. ``--version`` and ``models`` stay
        single-attempt: they have no equivalent transient failure mode.
        """

        attempts_left = QUOTA_PREFLIGHT_ATTEMPTS
        while True:
            try:
                quota_stdout = await self._run_bounded(
                    (
                        *self.config.command_prefix,
                        "-p",
                        "/quota",
                        "--output-format",
                        "json",
                    ),
                    environment,
                    work_dir,
                    "agy_auth_unavailable",
                )
                return self._parse_quota(quota_stdout)
            except ProviderAdapterError as exc:
                if exc.code != "agy_auth_unavailable":
                    raise
                attempts_left -= 1
                if attempts_left <= 0:
                    raise
                _LOGGER.warning(
                    "[agy-preflight] /quota probe failed (%s); retrying in %ss",
                    exc.code,
                    QUOTA_PREFLIGHT_BACKOFF_SECONDS,
                )
                await asyncio.sleep(QUOTA_PREFLIGHT_BACKOFF_SECONDS)

    def _validate_executable(self) -> None:
        if not self.config.require_official_executable:
            return
        if len(self.config.command_prefix) != 1:
            raise ProviderAdapterError("agy_executable_unofficial", fatal_generation=True)
        executable = Path(self.config.command_prefix[0])
        if executable.name.lower() != "agy.exe" or not executable.is_file():
            raise ProviderAdapterError("agy_executable_unofficial", fatal_generation=True)

    @staticmethod
    def _validate_account_default(profile: Path) -> None:
        settings_path = profile / ".gemini" / "antigravity-cli" / "settings.json"
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderAdapterError("agy_provider_settings_invalid", fatal_generation=True) from exc
        if not isinstance(settings, dict) or settings.get("modelProvider") != "account_default":
            raise ProviderAdapterError("agy_consumer_provider_required", fatal_generation=True)

    async def _spawn(self, layout: GenerationLayout) -> _ProcessSession:
        argv = [
            *self.config.command_prefix,
            "--agent",
            layout.agent_name,
            "--model",
            layout.execution_options.provider_model_slug,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--print-timeout",
            f"{int(self.config.hard_timeout_seconds)}s",
            # Headless AGY cannot answer an interactive Ask, so every
            # Ask-state approval is auto-granted. Explicit Deny rules still win
            # (Deny > Ask > Allow), keeping URL access closed; CP5 exposes only
            # the generation-private `exocore-memory` MCP server via scoped allow.
            "--dangerously-skip-permissions",
        ]
        if layout.execution_options.sandbox:
            argv.append("--sandbox")
        if layout.provider_session_id is not None:
            argv.extend(("--conversation", layout.provider_session_id))
        environment = self._isolated_environment(layout.profile)
        if layout.background is not None:
            redirect_temporary_files(environment, layout.root)
        if layout.background is not None and not layout.background.native:
            # No shell means no use for the token; a message that starts with
            # "/" is activity text, never a CLI command.
            environment.pop("GH_TOKEN", None)
            argv.append("--disable-slash-commands")
        creationflags = 0
        start_new_session = False
        if os.name == "nt":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            start_new_session = True
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=layout.work_dir,
                env=environment,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=creationflags,
                start_new_session=start_new_session,
                limit=self.config.max_frame_bytes,
            )
        except (OSError, ValueError) as exc:
            raise ProviderAdapterError("agy_spawn_failed", fatal_generation=True) from exc
        if process.stdout is None or process.stderr is None or process.stdin is None:
            process.kill()
            await process.wait()
            raise ProviderAdapterError("agy_pipe_setup_failed", fatal_generation=True)
        try:
            job_handle = self._assign_windows_job(process.pid)
        except ProviderAdapterError:
            process.kill()
            await process.wait()
            raise
        queue: asyncio.Queue[QueueItem] = asyncio.Queue()
        stdout_task = asyncio.create_task(self._pump("stdout", process.stdout, queue))
        stderr_task = asyncio.create_task(self._pump("stderr", process.stderr, queue))
        provisional = _ProcessSession(
            layout=layout,
            process=process,
            queue=queue,
            reader_tasks=(stdout_task, stderr_task),
            provider_session_id="",
            job_handle=job_handle,
        )
        try:
            tag, line = await self._next_item(
                provisional,
                self.config.init_timeout_seconds,
                "agy_init_timeout",
            )
            self._reject_oversize(tag, line, init=True)
            if tag == "stderr":
                _log_init_stderr(
                    line,
                    (*self.config.diagnostic_secret_values, self.config.github_token or ""),
                )
                raise ProviderAdapterError("agy_init_stderr", fatal_generation=True)
            if line is None:
                raise ProviderAdapterError("agy_init_eof", fatal_generation=True)
            acquired = parse_init(
                parse_line(line),
                layout.execution_options.provider_model_slug,
                layout.execution_options.effort,
            )
            if (
                layout.provider_session_id is not None
                and acquired.provider_session_id != layout.provider_session_id
            ):
                raise ProviderAdapterError("resume_identity_mismatch")
            provisional.provider_session_id = acquired.provider_session_id
            await self._assert_ready_after_init(provisional)
            return provisional
        except BaseException as original_error:
            try:
                await self._dispose_session(provisional, force=True)
            except BaseException:
                original_error.add_note("init cleanup also failed")
            raise

    def _reject_unsolicited_output(self, session: _ProcessSession) -> None:
        """Drain output that arrived between turns before the next request.

        Stderr lines are dropped with one warning per drain; any stdout line,
        stdout EOF or oversize frame still ends the generation.
        """

        first_stderr: bytes | None = None
        stderr_count = 0
        try:
            while True:
                try:
                    tag, line = session.queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                if line is _FRAME_OVERSIZE:
                    # Pre-request: the existing force-close path for this
                    # point is the fatal generation flag the adapter acts on.
                    raise ProviderAdapterError(
                        "agy_frame_oversize",
                        terminal_status="indeterminate",
                        fatal_generation=True,
                    )
                if tag == "stderr":
                    if line is not None:
                        stderr_count += 1
                        first_stderr = first_stderr or line
                    continue
                raise ProviderAdapterError(
                    "agy_unsolicited_output",
                    terminal_status="indeterminate",
                    fatal_generation=True,
                )
        finally:
            if stderr_count:
                _LOGGER.warning(
                    "[agy-stderr] between turns binding_id=%s: %s (+%d more)",
                    session.layout.binding_id,
                    "<withheld>"
                    if session.layout.background is not None
                    else _stderr_excerpt(first_stderr, self._stderr_secrets()),
                    stderr_count - 1,
                )

    def _stderr_secrets(self) -> tuple[str, ...]:
        return (*self.config.diagnostic_secret_values, self.config.github_token or "")

    @staticmethod
    def _record_turn_stderr(line: bytes, diagnostics: FailureDiagnostics) -> None:
        """Keep one turn stderr line as evidence; only the first is logged."""

        first = diagnostics.stderr_seen == 0
        text = diagnostics.record_stderr(line)
        if first:
            _LOGGER.warning("[agy-stderr] %s", text.strip()[:_STDERR_LOG_LIMIT])

    @staticmethod
    def _reject_oversize(
        tag: str,
        line: object,
        diagnostics: FailureDiagnostics | None = None,
        *,
        init: bool = False,
    ) -> None:
        """Fail on an over-limit frame before it can look like EOF or a line."""

        if line is not _FRAME_OVERSIZE:
            return
        if diagnostics is not None:
            diagnostics.observe_oversize(tag)
        if init:
            raise ProviderAdapterError("agy_frame_oversize", fatal_generation=True)
        raise ProviderAdapterError("agy_frame_oversize", terminal_status="indeterminate")

    async def _assert_ready_after_init(self, session: _ProcessSession) -> None:
        deadline = time.monotonic() + self.config.result_settle_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                tag, line = await asyncio.wait_for(session.queue.get(), timeout=remaining)
            except TimeoutError:
                return
            self._reject_oversize(tag, line, init=True)
            if tag == "stderr" and line is None:
                continue
            if tag == "stderr":
                _log_init_stderr(
                    line,
                    (*self.config.diagnostic_secret_values, self.config.github_token or ""),
                )
                raise ProviderAdapterError("agy_init_stderr", fatal_generation=True)
            if line is None:
                raise ProviderAdapterError("agy_exit_after_init", fatal_generation=True)
            raise ProviderAdapterError("agy_event_before_user", fatal_generation=True)

    async def _assert_quiet_after_result(
        self, session: _ProcessSession, diagnostics: FailureDiagnostics | None = None,
    ) -> None:
        deadline = time.monotonic() + self.config.result_settle_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                tag, line = await asyncio.wait_for(session.queue.get(), timeout=remaining)
            except TimeoutError:
                return
            self._reject_oversize(tag, line, diagnostics)
            if tag == "stderr" and line is None:
                continue
            if diagnostics is not None:
                diagnostics.observe(tag, line)
            if tag == "stderr":
                if diagnostics is not None:
                    self._record_turn_stderr(line, diagnostics)
                continue
            if line is None:
                raise ProviderAdapterError("agy_exit_after_result", terminal_status="indeterminate")
            payload = parse_line(line)
            if payload.get("event") == "result":
                raise ProviderAdapterError("agy_duplicate_result", terminal_status="indeterminate")
            raise ProviderAdapterError("agy_event_after_result", terminal_status="indeterminate")

    @staticmethod
    def _turn_wait_budget(
        *,
        elapsed: float,
        idle_timeout: float,
        hard_timeout: float,
    ) -> tuple[float, str]:
        """Return the next inactivity wait without mislabeling the hard ceiling."""

        remaining = hard_timeout - elapsed
        if remaining <= 0:
            raise ProviderAdapterError(
                "agy_hard_timeout",
                terminal_status="indeterminate",
            )
        if remaining <= idle_timeout:
            return remaining, "agy_hard_timeout"
        return idle_timeout, "agy_idle_timeout"

    async def _next_item(
        self,
        session: _ProcessSession,
        timeout: float,
        timeout_code: str,
    ) -> QueueItem:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderAdapterError(timeout_code, terminal_status="indeterminate")
            try:
                tag, line = await asyncio.wait_for(session.queue.get(), timeout=remaining)
            except TimeoutError as exc:
                raise ProviderAdapterError(timeout_code, terminal_status="indeterminate") from exc
            if tag == "stderr" and line is None:
                continue
            return tag, line

    async def _dispose_session(self, session: _ProcessSession, *, force: bool) -> None:
        process = session.process
        cleanup_failure: BaseException | None = None
        if process.returncode is None and not force:
            try:
                if process.stdin is not None:
                    process.stdin.close()
                    await asyncio.wait_for(
                        process.stdin.wait_closed(),
                        timeout=self.config.close_timeout_seconds,
                    )
                await asyncio.wait_for(process.wait(), timeout=self.config.close_timeout_seconds)
            except (BrokenPipeError, ConnectionError, TimeoutError) as exc:
                cleanup_failure = exc
        if process.returncode is None:
            try:
                await self._kill_tree(process)
            except BaseException as exc:
                if cleanup_failure is None:
                    cleanup_failure = exc
        for task in session.reader_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*session.reader_tasks, return_exceptions=True)
        if process.stdin is not None and not process.stdin.is_closing():
            process.stdin.close()
        job_failure: BaseException | None = None
        try:
            self._close_windows_job(session.job_handle)
        except BaseException as exc:
            job_failure = exc
        session.job_handle = None
        if job_failure is not None:
            raise ProviderAdapterError("agy_job_cleanup_failed") from job_failure
        if cleanup_failure is not None and process.returncode is None:
            raise ProviderAdapterError("agy_process_cleanup_failed") from cleanup_failure

    async def _kill_tree(self, process: asyncio.subprocess.Process) -> None:
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(process.pid),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=self.config.close_timeout_seconds)
            if killer.returncode not in (0, 128) and process.returncode is None:
                raise ProviderAdapterError("agy_process_tree_kill_failed")
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await asyncio.wait_for(process.wait(), timeout=self.config.close_timeout_seconds)

    async def _run_bounded(
        self,
        argv: tuple[str, ...],
        environment: dict[str, str],
        cwd: Path,
        error_code: str,
        *,
        allow_stderr: bool = False,
    ) -> bytes:
        process: asyncio.subprocess.Process | None = None
        job_handle: int | None = None
        original_failure: BaseException | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=environment,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=(
                    subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
                ),
                start_new_session=os.name != "nt",
            )
            job_handle = self._assign_windows_job(process.pid)
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=self.config.init_timeout_seconds,
            )
            if process.returncode != 0 or (stderr and not allow_stderr):
                raise ProviderAdapterError(error_code, fatal_generation=True)
            return stdout
        except ProviderAdapterError as exc:
            original_failure = exc
            raise
        except (OSError, TimeoutError) as exc:
            failure = ProviderAdapterError(error_code, fatal_generation=True)
            original_failure = failure
            raise failure from exc
        finally:
            if process is not None and process.returncode is None:
                try:
                    await self._kill_tree(process)
                except BaseException as cleanup_error:
                    if original_failure is None:
                        raise ProviderAdapterError("agy_preflight_cleanup_failed") from cleanup_error
                    original_failure.add_note("preflight process cleanup also failed")
            try:
                self._close_windows_job(job_handle)
            except BaseException as cleanup_error:
                if original_failure is None:
                    raise ProviderAdapterError("agy_preflight_cleanup_failed") from cleanup_error
                original_failure.add_note("preflight job cleanup also failed")

    @classmethod
    def _ensure_gateway_crash_job(cls) -> None:
        global _GATEWAY_CRASH_JOB_HANDLE
        if os.name != "nt" or _GATEWAY_CRASH_JOB_HANDLE is not None:
            return
        with _GATEWAY_CRASH_JOB_LOCK:
            if _GATEWAY_CRASH_JOB_HANDLE is None:
                _GATEWAY_CRASH_JOB_HANDLE = cls._assign_windows_job(os.getpid())

    @staticmethod
    def _assign_windows_job(process_id: int) -> int | None:
        if os.name != "nt":
            return None
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        )
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ProviderAdapterError("agy_job_create_failed", fatal_generation=True)
        process_handle = None
        try:
            limits = _JobObjectExtendedLimitInformation()
            limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(
                job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(limits),
                ctypes.sizeof(limits),
            ):
                raise ProviderAdapterError("agy_job_configure_failed", fatal_generation=True)
            process_handle = kernel32.OpenProcess(
                _PROCESS_TERMINATE | _PROCESS_SET_QUOTA,
                False,
                process_id,
            )
            if not process_handle:
                raise ProviderAdapterError("agy_job_open_process_failed", fatal_generation=True)
            if not kernel32.AssignProcessToJobObject(job, process_handle):
                raise ProviderAdapterError("agy_job_assign_failed", fatal_generation=True)
            return int(job)
        except BaseException:
            kernel32.CloseHandle(job)
            raise
        finally:
            if process_handle:
                kernel32.CloseHandle(process_handle)

    @staticmethod
    def _close_windows_job(job_handle: int | None) -> None:
        if os.name != "nt" or job_handle is None:
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        if not kernel32.CloseHandle(wintypes.HANDLE(job_handle)):
            raise ProviderAdapterError("agy_job_close_failed")

    def _isolated_environment(self, profile: Path | None) -> dict[str, str]:
        if any(os.environ.get(name) for name in _FORBIDDEN_AUTH_ENV):
            raise ProviderAdapterError("agy_forbidden_auth_environment", fatal_generation=True)
        environment = {
            name: value
            for name, value in os.environ.items()
            if not self._is_sensitive_environment_name(name)
        }
        for name in _FORBIDDEN_AUTH_ENV:
            environment.pop(name, None)
        environment.update(self.config.environment_overrides)
        if any(
            value and self._is_sensitive_environment_name(name)
            for name, value in self.config.environment_overrides.items()
        ):
            raise ProviderAdapterError("agy_sensitive_environment", fatal_generation=True)
        if any(environment.get(name) for name in _FORBIDDEN_AUTH_ENV):
            raise ProviderAdapterError("agy_forbidden_auth_environment", fatal_generation=True)
        if profile is not None:
            roaming = profile / "AppData" / "Roaming"
            local = profile / "AppData" / "Local"
            config = profile / ".config"
            cache = profile / ".cache"
            data = profile / ".local" / "share"
            temporary = profile / "Temp"
            controlled_roots = (
                profile,
                profile / "AppData",
                roaming,
                local,
                config,
                cache,
                profile / ".local",
                data,
                temporary,
            )
            if any(self._is_link_or_reparse(path) for path in controlled_roots):
                raise ProviderAdapterError("agy_profile_root_escape", fatal_generation=True)
            for path in (roaming, local, config, cache, data, temporary):
                path.mkdir(parents=True, exist_ok=True)
            environment["HOME"] = str(profile)
            environment["USERPROFILE"] = str(profile)
            environment["APPDATA"] = str(roaming)
            environment["LOCALAPPDATA"] = str(local)
            environment["XDG_CONFIG_HOME"] = str(config)
            environment["XDG_CACHE_HOME"] = str(cache)
            environment["XDG_DATA_HOME"] = str(data)
            environment["TEMP"] = str(temporary)
            environment["TMP"] = str(temporary)
        if self.config.github_token:
            environment["GH_TOKEN"] = self.config.github_token
        return environment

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
    def _is_sensitive_environment_name(name: str) -> bool:
        upper = name.upper()
        return (
            upper.startswith("EXOCORE_RUNTIME_")
            or any(
                marker in upper
                for marker in ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "CREDENTIAL")
            )
        )

    @staticmethod
    async def _pump(
        tag: str,
        stream: asyncio.StreamReader,
        queue: asyncio.Queue[QueueItem],
    ) -> None:
        # Exactly one closing marker per stream: EOF, or oversize instead of it.
        closing: bytes | _FrameOversize | None = None
        try:
            while True:
                try:
                    line = await stream.readline()
                except ValueError:
                    # StreamReader's limit overrun: the line is lost, so the
                    # stream can no longer be trusted to stay frame-aligned.
                    closing = _FRAME_OVERSIZE
                    break
                if not line:
                    break
                await queue.put((tag, line))
        finally:
            await queue.put((tag, closing))

    @staticmethod
    def _parse_models(stdout: bytes) -> frozenset[str]:
        try:
            text = stdout.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ProviderAdapterError("agy_models_unavailable", fatal_generation=True) from exc
        slugs = frozenset(
            line.split(maxsplit=1)[0]
            for line in text.splitlines()
            if line.strip()
        )
        if not slugs or any(not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", slug) for slug in slugs):
            raise ProviderAdapterError("agy_models_unavailable", fatal_generation=True)
        return slugs

    @staticmethod
    def _parse_quota(stdout: bytes) -> dict[str, int]:
        try:
            payload = json.loads(stdout.decode("utf-8", errors="strict"))
            usage = payload["usage"]
            command = payload["command"]
            groups = command["data"]["groups"]
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ProviderAdapterError("agy_auth_unavailable", fatal_generation=True) from exc
        # `/quota` is a health/auth sentinel, not workload. The zero-turn/zero-usage
        # invariant is deliberate drift detection: if a future AGY build starts
        # billing this preflight, generation acquisition must fail closed rather
        # than silently spend a model turn.
        if payload.get("status") != "SUCCESS" or payload.get("num_turns") != 0:
            raise ProviderAdapterError("agy_auth_unavailable", fatal_generation=True)
        if not isinstance(usage, dict) or any(value != 0 for value in usage.values()):
            raise ProviderAdapterError("agy_quota_not_zero_turn", fatal_generation=True)
        snapshot: dict[str, int] = {}
        if not isinstance(groups, list):
            raise ProviderAdapterError("agy_auth_unavailable", fatal_generation=True)
        for group in groups:
            if not isinstance(group, dict) or group.get("name") != "Gemini Models":
                continue
            for bucket in group.get("buckets", []):
                if not isinstance(bucket, dict):
                    continue
                window = bucket.get("window")
                remaining = bucket.get("remaining_fraction")
                if window in {"5h", "weekly"} and isinstance(remaining, (int, float)):
                    snapshot[str(window)] = round(float(remaining) * 100)
        if set(snapshot) != {"5h", "weekly"}:
            raise ProviderAdapterError("agy_auth_unavailable", fatal_generation=True)
        return snapshot
