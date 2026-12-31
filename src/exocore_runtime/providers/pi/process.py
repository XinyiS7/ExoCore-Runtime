"""Pi CLI RPC process supervision with strict framing, Job Object, and zero settings writes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from uuid import uuid4

from exocore_runtime.contracts import (
    ProcessExecutionOptions,
    ProviderEvent,
    ProviderGeneration,
    RuntimeToolPolicy,
)
from exocore_runtime.errors import ProviderAdapterError
from exocore_runtime.providers.background import (
    BACKGROUND_MCP_SERVER_NAME,
    BackgroundPolicy,
    pi_tool_name,
    redirect_temporary_files,
)
from exocore_runtime.providers.mcp_policy import MCP_SERVER_NAME
from exocore_runtime.providers.pi.capabilities import parse_pi_model_slug
from exocore_runtime.providers.pi.normalizer import PiTurnNormalizer, parse_rpc_line


_LOGGER = logging.getLogger(__name__)
_STDERR_LOG_LIMIT = 300
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PI_CRASH_JOB_HANDLE: int | None = None
_PI_CRASH_JOB_LOCK = threading.Lock()

EXOCORE_PI_EXTENSION_PATH = Path(__file__).resolve().with_name("exocore_extension.ts")
_PI_MCP_TOOL_GLOB = f"mcp__{MCP_SERVER_NAME.replace('-', '_')}__*"


class _FrameOversize:
    """Queue sentinel marking a stdout frame that exceeded ``max_frame_bytes``."""

    __slots__ = ()


_FRAME_OVERSIZE = _FrameOversize()
QueueItem = tuple[str, bytes | _FrameOversize | None]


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


def _assign_to_crash_job(pid: int) -> None:
    if os.name != "nt":
        return
    global _PI_CRASH_JOB_HANDLE
    kernel32 = ctypes.windll.kernel32
    with _PI_CRASH_JOB_LOCK:
        if _PI_CRASH_JOB_HANDLE is None:
            handle = kernel32.CreateJobObjectW(None, None)
            if not handle:
                return
            info = _JobObjectExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                handle,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(handle)
                return
            _PI_CRASH_JOB_HANDLE = int(handle)
        job_handle = _PI_CRASH_JOB_HANDLE
    proc_handle = kernel32.OpenProcess(_PROCESS_TERMINATE | _PROCESS_SET_QUOTA, False, pid)
    if not proc_handle:
        return
    try:
        kernel32.AssignProcessToJobObject(wintypes.HANDLE(job_handle), proc_handle)
    finally:
        kernel32.CloseHandle(proc_handle)


def _stderr_excerpt(line: bytes | None, secret_values: tuple[str, ...] = ()) -> str:
    excerpt = (line or b"").decode("utf-8", errors="replace").strip()
    for secret in secret_values:
        if secret:
            excerpt = excerpt.replace(secret, "[REDACTED]")
    return excerpt[:_STDERR_LOG_LIMIT]


def pi_tools_for_policy(
    tool_policy: RuntimeToolPolicy,
    *,
    enable_web_search: bool = False,
    mcp_tools: tuple[str, ...] = (_PI_MCP_TOOL_GLOB,),
) -> tuple[str, ...]:
    """Compute exact Pi ``--tools`` list for one generation's tier policy."""

    if tool_policy.agent_type == "standard":
        tools: list[str] = ["read", "grep", "find", "ls", "write"]
        if tool_policy.allow_append:
            tools.append("append")
        tools.append("tool_search")
        if enable_web_search:
            tools.append("web_search")
        return (*tools, *mcp_tools)
    # g045 keeps full native authority without narrowing.
    tools = ["read", "edit", "write", "bash", "grep", "find", "ls"]
    if tool_policy.allow_append:
        tools.append("append")
    tools.append("tool_search")
    if enable_web_search:
        tools.append("web_search")
    return (*tools, *mcp_tools)


def _default_extra_extensions() -> tuple[str, ...]:
    home = Path.home()
    candidates = (
        home / ".pi" / "agent" / "npm" / "node_modules" / "pi-commandcode-provider" / "index.ts",
        home / ".pi" / "agent" / "extensions" / "gemini-search.ts",
    )
    return tuple(str(path.resolve()) for path in candidates if path.is_file())


@dataclass(frozen=True)
class PiProcessConfig:
    command_prefix: tuple[str, ...]
    extra_extensions: tuple[str, ...] = ()
    init_timeout_seconds: float = 20.0
    idle_timeout_seconds: float = 300.0
    hard_timeout_seconds: float = 1800.0
    close_timeout_seconds: float = 5.0
    cancel_settle_seconds: float = 3.0
    max_frame_bytes: int = 16 * 1024 * 1024
    mcp_startup_wait_ms: int = 15000
    environment_overrides: Mapping[str, str] = field(default_factory=dict, repr=False)
    diagnostic_secret_values: tuple[str, ...] = field(default=(), repr=False)

    @classmethod
    def official(
        cls,
        executable: str | None = None,
        *,
        extra_extensions: tuple[str, ...] = (),
        **kwargs,
    ) -> "PiProcessConfig":
        command_prefix: tuple[str, ...]
        if executable:
            candidate = Path(executable)
            if candidate.is_file() and candidate.suffix.lower() in {".js", ".mjs", ".cjs"}:
                node_bin = shutil.which("node") or "node"
                command_prefix = (node_bin, str(candidate.resolve()))
            else:
                resolved = shutil.which(executable) or str(candidate)
                command_prefix = (resolved,)
        else:
            launcher = Path.home() / ".pi" / "agent" / "bin" / "pi-launcher.js"
            node_bin = shutil.which("node")
            if launcher.is_file() and node_bin is not None:
                command_prefix = (str(Path(node_bin).resolve()), str(launcher.resolve()))
            else:
                pi_bin = shutil.which("pi")
                command_prefix = (str(Path(pi_bin).resolve()),) if pi_bin else ("pi",)
        resolved_exts = extra_extensions or _default_extra_extensions()
        return cls(
            command_prefix=command_prefix,
            extra_extensions=tuple(resolved_exts),
            **kwargs,
        )

    @property
    def web_search_enabled(self) -> bool:
        return any("gemini-search" in Path(ext).name.lower() for ext in self.extra_extensions)


@dataclass(frozen=True)
class PiGenerationLayout:
    binding_id: str
    generation_id: str
    root: Path
    work_dir: Path
    sessions_dir: Path
    mailbox_root: Path
    system_prompt_path: Path
    system_prompt_sha256: str
    permissions_path: Path
    active_turn_ro_roots_path: Path
    mcp_config_path: Path
    mcp_log_path: Path
    mcp_config_sha256: str
    # Foreground sets ``tool_policy``, background sets ``background``; only a
    # ``native_and_relay`` background carries both.
    tool_policy: RuntimeToolPolicy | None
    tool_policy_sha256: str
    provider_session_id: str | None
    session_file: Path | None
    execution_options: ProcessExecutionOptions
    mcp_tool_names: tuple[str, ...] = ()
    background: BackgroundPolicy | None = None


@dataclass
class _PiSession:
    layout: PiGenerationLayout
    process: asyncio.subprocess.Process
    queue: asyncio.Queue[QueueItem]
    reader_tasks: tuple[asyncio.Task[None], asyncio.Task[None]]
    provider_session_id: str
    session_file: Path | None = None
    active_request_id: str | None = None
    last_stderr: bytes | None = None


class PiProcessSupervisor:
    """Supervises one isolated ``pi --mode rpc`` process per active generation."""

    def __init__(self, config: PiProcessConfig) -> None:
        self.config = config
        self._sessions: dict[str, _PiSession] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()
        self._candidates: dict[tuple[str, str], ProviderEvent] = {}
        self._abandonments: dict[tuple[str, str], asyncio.Task[str]] = {}
        self._abandoned_outcomes: dict[tuple[str, str], str] = {}

    async def _binding_lock(self, binding_id: str) -> asyncio.Lock:
        async with self._locks_guard:
            return self._locks.setdefault(binding_id, asyncio.Lock())

    def request_candidate(self, binding_id: str, request_id: str) -> ProviderEvent | None:
        return self._candidates.get((binding_id, request_id))

    async def settle_abandonment(self, binding_id: str, request_id: str) -> str | None:
        key = (binding_id, request_id)
        task = self._abandonments.get(key)
        if task is not None:
            return await asyncio.shield(task)
        return self._abandoned_outcomes.get(key)

    def discard_request_proofs(self, binding_id: str, request_id: str) -> None:
        key = (binding_id, request_id)
        self._candidates.pop(key, None)
        self._abandoned_outcomes.pop(key, None)
        task = self._abandonments.get(key)
        if task is not None and task.done():
            self._abandonments.pop(key, None)

    def discard_binding_proofs(self, binding_id: str) -> None:
        for store in (self._candidates, self._abandoned_outcomes):
            for key in [k for k in store if k[0] == binding_id]:
                store.pop(key, None)
        for key in [k for k in self._abandonments if k[0] == binding_id]:
            task = self._abandonments[key]
            if task.done():
                self._abandonments.pop(key, None)

    async def ensure(
        self,
        layout: PiGenerationLayout,
    ) -> tuple[ProviderGeneration, Path | None]:
        lock = await self._binding_lock(layout.binding_id)
        async with lock:
            existing = self._sessions.get(layout.binding_id)
            if existing is not None and self._session_matches(existing, layout):
                return (
                    ProviderGeneration(
                        provider_session_id=existing.provider_session_id,
                        observed_model=layout.execution_options.provider_model_slug,
                        observed_effort=layout.execution_options.effort,
                    ),
                    existing.session_file,
                )
            if existing is not None:
                await self._close_session(layout.binding_id, existing, force=False)
            session = await self._spawn_and_handshake(layout)
            self._sessions[layout.binding_id] = session
            return (
                ProviderGeneration(
                    provider_session_id=session.provider_session_id,
                    observed_model=layout.execution_options.provider_model_slug,
                    observed_effort=layout.execution_options.effort,
                ),
                session.session_file,
            )

    async def stream_turn(
        self,
        binding_id: str,
        request_id: str,
        *,
        prompt_message: str,
        images: list[dict[str, str]] | None = None,
        on_session_file: callable | None = None,
    ) -> AsyncIterator[ProviderEvent]:
        lock = await self._binding_lock(binding_id)
        async with lock:
            session = self._sessions.get(binding_id)
            if session is None or session.process.returncode is not None:
                raise ProviderAdapterError(
                    "pi_process_not_ready",
                    terminal_status="indeterminate",
                )
            if session.active_request_id is not None:
                raise ProviderAdapterError(
                    "pi_turn_already_active",
                    terminal_status="indeterminate",
                )
            session.active_request_id = request_id

        background = session.layout.background
        normalizer = PiTurnNormalizer(
            session.layout.mcp_tool_names,
            BACKGROUND_MCP_SERVER_NAME if background is not None else MCP_SERVER_NAME,
        )
        cmd_id = f"prompt-{uuid4().hex[:12]}"
        payload: dict[str, object] = {
            "id": cmd_id,
            "type": "prompt",
            "message": prompt_message,
        }
        if images:
            payload["images"] = images

        try:
            await self._write_rpc_line(session, payload)
            prompt_ack = False
            started = time.monotonic()
            while not normalizer.settled:
                elapsed = time.monotonic() - started
                remaining_hard = self.config.hard_timeout_seconds - elapsed
                if remaining_hard <= 0:
                    await self.close_binding(binding_id, force=True)
                    raise ProviderAdapterError(
                        "pi_turn_hard_timeout",
                        terminal_status="indeterminate",
                    )
                timeout = min(self.config.idle_timeout_seconds, remaining_hard)
                try:
                    kind, raw = await asyncio.wait_for(session.queue.get(), timeout=timeout)
                except asyncio.TimeoutError as exc:
                    await self.close_binding(binding_id, force=True)
                    raise ProviderAdapterError(
                        "pi_turn_idle_timeout",
                        terminal_status="indeterminate",
                    ) from exc

                if kind == "stderr":
                    if isinstance(raw, bytes):
                        session.last_stderr = raw
                        _LOGGER.debug(
                            "[pi-stderr] binding=%s %s",
                            binding_id,
                            "<withheld>"
                            if background is not None
                            else _stderr_excerpt(
                                raw, self.config.diagnostic_secret_values
                            ),
                        )
                    continue

                if raw is _FRAME_OVERSIZE:
                    await self.close_binding(binding_id, force=True)
                    raise ProviderAdapterError(
                        "pi_frame_oversize",
                        terminal_status="indeterminate",
                    )
                if raw is None:
                    await self.close_binding(binding_id, force=True)
                    raise ProviderAdapterError(
                        "pi_unexpected_eof",
                        terminal_status="indeterminate",
                    )

                record = parse_rpc_line(raw)
                if record.get("type") == "response" and record.get("id") == cmd_id:
                    if not record.get("success"):
                        await self.close_binding(binding_id, force=True)
                        raise ProviderAdapterError(
                            "pi_prompt_rejected",
                            terminal_status="failed",
                        )
                    prompt_ack = True
                    continue
                if record.get("type") == "response":
                    # Ignore late responses for auxiliary commands (e.g. clear_queue/abort).
                    continue
                if record.get("type") == "extension_ui_request":
                    method = record.get("method")
                    if method in {"select", "confirm", "input", "editor"} and isinstance(
                        record.get("id"), str
                    ):
                        # Non-interactive headless runtime: immediately cancel unexpected dialogs.
                        await self._write_rpc_line(
                            session,
                            {
                                "type": "extension_ui_response",
                                "id": record["id"],
                                "cancelled": True,
                            },
                        )
                    continue

                events = normalizer.consume(record)
                for event in events:
                    if event.event_type in {"done", "error"}:
                        self._candidates[(binding_id, request_id)] = event
                        if session.session_file is None:
                            updated = await self._refresh_session_file(session)
                            if updated is not None and on_session_file is not None:
                                on_session_file(updated)
                        async with lock:
                            if session.active_request_id == request_id:
                                session.active_request_id = None
                    yield event

            if not prompt_ack:
                _LOGGER.debug("Pi turn settled before explicit prompt ack: binding=%s", binding_id)
        except asyncio.CancelledError:
            self._schedule_abandonment(binding_id, request_id)
            raise
        finally:
            async with lock:
                if session.active_request_id == request_id:
                    session.active_request_id = None

    def _schedule_abandonment(self, binding_id: str, request_id: str) -> None:
        key = (binding_id, request_id)
        if key in self._candidates or key in self._abandonments:
            return
        task = asyncio.create_task(self._dispose_abandoned(binding_id, request_id))
        self._abandonments[key] = task

    async def _dispose_abandoned(self, binding_id: str, request_id: str) -> str:
        key = (binding_id, request_id)
        try:
            outcome = await self.dispose_request(binding_id, request_id)
            result = "disposed" if outcome in {"active", "prestart"} else "none"
            self._abandoned_outcomes[key] = result
            return result
        finally:
            self._abandonments.pop(key, None)

    async def dispose_request(self, binding_id: str, request_id: str) -> str:
        lock = await self._binding_lock(binding_id)
        async with lock:
            session = self._sessions.get(binding_id)
            if session is None:
                return "none"
            if session.active_request_id == request_id:
                await self._abort_and_close_session(binding_id, session)
                return "active"
            if session.active_request_id is None:
                await self._close_session(binding_id, session, force=True)
                return "prestart"
            return "none"

    async def close_binding(self, binding_id: str, *, force: bool = False) -> None:
        lock = await self._binding_lock(binding_id)
        async with lock:
            session = self._sessions.get(binding_id)
            if session is not None:
                await self._close_session(binding_id, session, force=force)

    async def shutdown(self) -> None:
        binding_ids = tuple(self._sessions.keys())
        for binding_id in binding_ids:
            await self.close_binding(binding_id, force=True)

    @staticmethod
    def _session_matches(session: _PiSession, layout: PiGenerationLayout) -> bool:
        if session.process.returncode is not None:
            return False
        prev = session.layout
        return (
            prev.execution_options == layout.execution_options
            and prev.tool_policy_sha256 == layout.tool_policy_sha256
            and prev.mcp_config_sha256 == layout.mcp_config_sha256
            and prev.system_prompt_sha256 == layout.system_prompt_sha256
            and prev.work_dir == layout.work_dir
            and prev.mcp_tool_names == layout.mcp_tool_names
        )

    def _build_command(self, layout: PiGenerationLayout) -> list[str]:
        provider, model_id = parse_pi_model_slug(layout.execution_options.provider_model_slug)
        tool_arguments, extensions = self._tool_surface(layout)
        cmd = [
            *self.config.command_prefix,
            "--mode",
            "rpc",
            "--offline",
            "--no-extensions",
            "--no-mcp",
            "--no-skills",
            "--no-prompt-templates",
            "--no-themes",
            "--no-context-files",
            "--no-approve",
            "--provider",
            provider,
            "--model",
            model_id,
            "--thinking",
            layout.execution_options.effort,
            "--models",
            layout.execution_options.provider_model_slug,
            *tool_arguments,
            "--system-prompt",
            str(layout.system_prompt_path),
        ]
        for extension in extensions:
            cmd.extend(["-e", extension])
        if layout.session_file is not None:
            cmd.extend(["--session", str(layout.session_file)])
        else:
            cmd.extend(
                [
                    "--session-dir",
                    str(layout.sessions_dir),
                    "--session-id",
                    layout.generation_id,
                ]
            )
        return cmd

    def _tool_surface(
        self, layout: PiGenerationLayout
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Tool arguments and extensions; every mode states its surface explicitly."""

        runtime_extension = str(EXOCORE_PI_EXTENSION_PATH)
        if layout.background is None or layout.background.native:
            if layout.tool_policy is None:
                raise ProviderAdapterError("pi_tool_policy_required", fatal_generation=True)
            mcp_tools = (
                {"mcp_tools": tuple(pi_tool_name(name) for name in layout.mcp_tool_names)}
                if layout.background is not None
                else {}
            )
            tools = pi_tools_for_policy(
                layout.tool_policy,
                enable_web_search=self.config.web_search_enabled,
                **mcp_tools,
            )
            return ("--tools", ",".join(tools)), (
                "builtin:tool-search",
                runtime_extension,
                *self.config.extra_extensions,
            )
        # Model providers arrive as extensions too; only the search tool is left out.
        extensions = (
            runtime_extension,
            *(
                extension
                for extension in self.config.extra_extensions
                if "gemini-search" not in Path(extension).name.lower()
            ),
        )
        if not layout.background.has_tools:
            return ("--no-tools",), extensions
        names = ",".join(pi_tool_name(name) for name in layout.mcp_tool_names)
        return ("--no-builtin-tools", "--tools", names), extensions

    def _build_environment(self, layout: PiGenerationLayout) -> dict[str, str]:
        env = dict(os.environ)
        env.update(self.config.environment_overrides)
        env["EXOCORE_PI_PERMISSIONS_PATH"] = str(layout.permissions_path)
        env["EXOCORE_PI_ACTIVE_TURN_ROOTS_PATH"] = str(layout.active_turn_ro_roots_path)
        env["EXOCORE_PI_MCP_CONFIG_PATH"] = str(layout.mcp_config_path)
        env["EXOCORE_PI_MCP_LOG_PATH"] = str(layout.mcp_log_path)
        env["EXOCORE_PI_MCP_STARTUP_WAIT_MS"] = str(self.config.mcp_startup_wait_ms)
        env["EXOCORE_PI_MAILBOX_ROOT"] = str(layout.mailbox_root)
        if layout.background is not None:
            if not layout.background.native:
                env.pop("EXOCORE_PI_ACTIVE_TURN_ROOTS_PATH")
            if not layout.background.has_tools:
                env.pop("EXOCORE_PI_MCP_CONFIG_PATH")
            redirect_temporary_files(env, layout.root)
        return env

    async def _spawn_and_handshake(self, layout: PiGenerationLayout) -> _PiSession:
        cmd = self._build_command(layout)
        env = self._build_environment(layout)
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if os.name == "nt"
            else 0
        )
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(layout.work_dir),
                env=env,
                creationflags=creationflags,
            )
        except FileNotFoundError as exc:
            raise ProviderAdapterError("pi_executable_missing", fatal_generation=True) from exc
        except OSError as exc:
            raise ProviderAdapterError("pi_spawn_failed", fatal_generation=True) from exc

        if process.pid is not None:
            _assign_to_crash_job(process.pid)

        queue: asyncio.Queue[QueueItem] = asyncio.Queue()
        stdout_task = asyncio.create_task(
            self._drain_stream(process.stdout, "stdout", queue, self.config.max_frame_bytes)
        )
        stderr_task = asyncio.create_task(
            self._drain_stream(process.stderr, "stderr", queue, 64 * 1024)
        )
        session = _PiSession(
            layout=layout,
            process=process,
            queue=queue,
            reader_tasks=(stdout_task, stderr_task),
            provider_session_id=layout.provider_session_id or layout.generation_id,
            session_file=layout.session_file,
        )
        try:
            state_resp = await self._rpc_call(
                session,
                {"type": "get_state"},
                timeout=self.config.init_timeout_seconds,
            )
            if not state_resp.get("success") or not isinstance(state_resp.get("data"), dict):
                raise ProviderAdapterError("pi_init_state_failed", fatal_generation=True)
            state_data = state_resp["data"]
            observed_session_id = state_data.get("sessionId")
            if not isinstance(observed_session_id, str) or not observed_session_id:
                raise ProviderAdapterError("pi_init_session_missing", fatal_generation=True)
            if (
                layout.provider_session_id is not None
                and observed_session_id != layout.provider_session_id
            ):
                raise ProviderAdapterError("resume_identity_mismatch", fatal_generation=True)
            session.provider_session_id = observed_session_id
            raw_session_file = state_data.get("sessionFile")
            if isinstance(raw_session_file, str) and raw_session_file:
                candidate_file = Path(raw_session_file)
                if candidate_file.is_file():
                    session.session_file = candidate_file.resolve()

            models_resp = await self._rpc_call(
                session,
                {"type": "get_available_models"},
                timeout=self.config.init_timeout_seconds,
            )
            if not models_resp.get("success") or not isinstance(models_resp.get("data"), dict):
                raise ProviderAdapterError("frozen_execution_unavailable")
            models = models_resp["data"].get("models")
            expected_provider, expected_model_id = parse_pi_model_slug(
                layout.execution_options.provider_model_slug
            )
            matched = isinstance(models, list) and any(
                isinstance(entry, dict)
                and entry.get("provider") == expected_provider
                and entry.get("id") == expected_model_id
                for entry in models
            )
            if not matched:
                raise ProviderAdapterError("frozen_execution_unavailable")
            return session
        except BaseException:
            await self._close_session(layout.binding_id, session, force=True)
            raise

    async def _refresh_session_file(self, session: _PiSession) -> Path | None:
        try:
            resp = await self._rpc_call(
                session,
                {"type": "get_state"},
                timeout=min(5.0, self.config.init_timeout_seconds),
            )
        except Exception:
            return None
        data = resp.get("data") if isinstance(resp, dict) else None
        raw_file = data.get("sessionFile") if isinstance(data, dict) else None
        if isinstance(raw_file, str) and raw_file:
            candidate = Path(raw_file)
            if candidate.is_file():
                session.session_file = candidate.resolve()
                return session.session_file
        return None

    async def _rpc_call(
        self,
        session: _PiSession,
        command: dict[str, object],
        *,
        timeout: float,
    ) -> dict[str, object]:
        cmd_id = f"rpc-{uuid4().hex[:12]}"
        await self._write_rpc_line(session, {"id": cmd_id, **command})
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderAdapterError("pi_init_timeout", fatal_generation=True)
            try:
                kind, raw = await asyncio.wait_for(session.queue.get(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise ProviderAdapterError("pi_init_timeout", fatal_generation=True) from exc
            if kind == "stderr":
                if isinstance(raw, bytes):
                    session.last_stderr = raw
                continue
            if raw is _FRAME_OVERSIZE or raw is None:
                if session.last_stderr:
                    _LOGGER.warning(
                        "[pi-init] stderr: %s",
                        _stderr_excerpt(
                            session.last_stderr, self.config.diagnostic_secret_values
                        ),
                    )
                raise ProviderAdapterError("pi_init_eof", fatal_generation=True)
            record = parse_rpc_line(raw)
            if record.get("type") == "response" and record.get("id") == cmd_id:
                return record

    @staticmethod
    async def _write_rpc_line(session: _PiSession, payload: dict[str, object]) -> None:
        stdin = session.process.stdin
        if stdin is None or stdin.is_closing():
            raise ProviderAdapterError("pi_stdin_closed", terminal_status="indeterminate")
        encoded = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        try:
            stdin.write(encoded)
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise ProviderAdapterError("pi_stdin_write_failed", terminal_status="indeterminate") from exc

    @staticmethod
    async def _drain_stream(
        stream: asyncio.StreamReader | None,
        kind: str,
        queue: asyncio.Queue[QueueItem],
        max_frame_bytes: int,
    ) -> None:
        if stream is None:
            await queue.put((kind, None))
            return
        buffer = bytearray()
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    if buffer:
                        await queue.put((kind, bytes(buffer)))
                    await queue.put((kind, None))
                    return
                buffer.extend(chunk)
                while True:
                    newline = buffer.find(b"\n")
                    if newline == -1:
                        if len(buffer) > max_frame_bytes:
                            await queue.put((kind, _FRAME_OVERSIZE))
                            return
                        break
                    if newline > max_frame_bytes:
                        await queue.put((kind, _FRAME_OVERSIZE))
                        return
                    line = bytes(buffer[:newline])
                    del buffer[: newline + 1]
                    if line.endswith(b"\r"):
                        line = line[:-1]
                    await queue.put((kind, line))
        except asyncio.CancelledError:
            raise
        except Exception:
            await queue.put((kind, None))

    async def _abort_and_close_session(self, binding_id: str, session: _PiSession) -> None:
        """Send ``clear_queue`` + ``abort``, wait briefly for settle, then close."""

        try:
            await self._write_rpc_line(session, {"id": f"cq-{uuid4().hex[:8]}", "type": "clear_queue"})
            await self._write_rpc_line(session, {"id": f"ab-{uuid4().hex[:8]}", "type": "abort"})
            deadline = time.monotonic() + self.config.cancel_settle_seconds
            while time.monotonic() < deadline and session.process.returncode is None:
                remaining = deadline - time.monotonic()
                try:
                    kind, raw = await asyncio.wait_for(session.queue.get(), timeout=min(0.25, remaining))
                except asyncio.TimeoutError:
                    continue
                if kind == "stdout" and isinstance(raw, bytes):
                    try:
                        rec = parse_rpc_line(raw)
                    except ProviderAdapterError:
                        continue
                    if rec.get("type") == "agent_settled":
                        break
                elif kind == "stdout" and raw is None:
                    break
        except Exception:
            pass
        await self._close_session(binding_id, session, force=True)

    async def _close_session(
        self,
        binding_id: str,
        session: _PiSession,
        *,
        force: bool,
    ) -> None:
        if self._sessions.get(binding_id) is session:
            self._sessions.pop(binding_id, None)
        proc = session.process
        try:
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
        except Exception:
            pass
        if proc.returncode is None:
            if not force:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=self.config.close_timeout_seconds)
                except asyncio.TimeoutError:
                    force = True
            if force and proc.returncode is None:
                await self._terminate_process_tree(proc)
        for task in session.reader_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*session.reader_tasks, return_exceptions=True)

    @staticmethod
    async def _terminate_process_tree(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        if os.name == "nt" and proc.pid is not None:
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(proc.pid),
                    "/T",
                    "/F",
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                await asyncio.wait_for(killer.wait(), timeout=5.0)
            except Exception:
                pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            pass
