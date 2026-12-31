"""Provider-neutral policy of one-shot background generations (XinyiS7/ExoCore#191).

改动指南（Change Guide）
- 职责：后台模式的私有落盘（`control/background_execution.json`、`control/relay_auth.json`）、
  identity 复核、relay MCP 子进程启动参数、临时目录重定向。两个 provider 只消费 `BackgroundPolicy`。
- 凭据：`relay_url` / `relay_token` 只存在于 `control/relay_auth.json`，MCP argv 只带该文件路径；
  不得进入 identity、argv、日志或 SQLite。
- 一次性：后台 generation 不重建丢失的元数据、不升级旧声明；对不上即 fatal，由清理 owner 回收。
- 前台不经过本模块；`tool_policy=None` 的前台语义不因后台而放宽。
- `native_and_relay` 的工具清单、权限与 work_dir 一律取前台 g045 的那一份，不在后台另写；
  profile、session、暂存与临时目录仍属本 generation，清理不碰外部 work_dir。
- 测试：`tests/unit/test_background_execution.py`、`tests/integration/test_background_providers.py`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path

from exocore_runtime.contracts import (
    BackgroundExecutionSpec,
    RuntimeMcpTool,
    RuntimeToolPolicy,
    background_execution_identity_digest,
    generation_identity_parts,
    tool_policy_identity_digest,
)
from exocore_runtime.errors import ProviderAdapterError
from exocore_runtime.providers.control import CanonicalControlStore
from exocore_runtime.state_store import GenerationRecord


BACKGROUND_MCP_SERVER_NAME = "exocore-background"
BACKGROUND_EXECUTION_NAME = "background_execution.json"
RELAY_AUTH_NAME = "relay_auth.json"
_RELAY_SERVER_MODULE = "engines.mcp.servers.background_relay.server"


@dataclass(frozen=True)
class BackgroundPolicy:
    """What a provider needs to launch one background generation."""

    tools_mode: str
    relay_token: str | None = field(default=None, repr=False)

    @property
    def has_tools(self) -> bool:
        return self.tools_mode != "none"

    @property
    def native(self) -> bool:
        """The provider's foreground g045 tools, permissions and work_dir apply."""

        return self.tools_mode == "native_and_relay"

    @property
    def secret_values(self) -> tuple[str, ...]:
        return (self.relay_token,) if self.relay_token else ()


def write_background_policy(root: Path, spec: BackgroundExecutionSpec) -> BackgroundPolicy:
    root.mkdir(parents=True, exist_ok=True)
    store = CanonicalControlStore(root)
    store.write_canonical(
        BACKGROUND_EXECUTION_NAME, json.dumps({"tools_mode": spec.tools_mode})
    )
    if spec.tools_mode != "none":
        store.write_canonical(
            RELAY_AUTH_NAME,
            json.dumps({"relay_url": spec.relay_url, "relay_token": spec.relay_token}),
        )
    return BackgroundPolicy(spec.tools_mode, spec.relay_token)


def load_background_policy(root: Path) -> BackgroundPolicy:
    store = CanonicalControlStore(root)
    try:
        tools_mode = json.loads(store.read_canonical(BACKGROUND_EXECUTION_NAME))["tools_mode"]
        if tools_mode == "none":
            return BackgroundPolicy("none")
        auth = json.loads(store.read_canonical(RELAY_AUTH_NAME))
        spec = BackgroundExecutionSpec(tools_mode=tools_mode, **auth)
    except (ValueError, KeyError, TypeError):
        # ``ValidationError`` is a ``ValueError``; its text could quote the token.
        raise ProviderAdapterError(
            "background_policy_invalid", fatal_generation=True
        ) from None
    return BackgroundPolicy(spec.tools_mode, spec.relay_token)


def background_work_dir(
    policy: BackgroundPolicy | BackgroundExecutionSpec, root: Path, external: Path | None
) -> Path:
    """Process cwd; files a native activity writes must outlive its generation."""

    if policy.tools_mode != "native_and_relay":
        return root / "workspace"
    if external is None:
        raise ProviderAdapterError("background_work_dir_unconfigured", fatal_generation=True)
    return external


def require_background_identity(
    generation: GenerationRecord,
    metadata: dict[str, object],
    policy: BackgroundPolicy,
    tool_policy: RuntimeToolPolicy | None = None,
) -> None:
    """Prove the on-disk mode and rules are the ones this row was created with."""

    rules_digest = metadata.get("project_rules_sha256")
    if (
        generation_identity_parts(
            runtime_kind=generation.runtime_kind,
            bootstrap_fingerprint=generation.bootstrap_fingerprint,
            system_instructions_digest=generation.system_instructions_sha256,
            project_rules_digest=rules_digest if isinstance(rules_digest, str) else None,
            tool_policy_digest=tool_policy_identity_digest(tool_policy),
            background_execution_digest=background_execution_identity_digest(
                policy.tools_mode
            ),
        )
        != generation.identity_hash
    ):
        raise ProviderAdapterError("background_identity_mismatch", fatal_generation=True)


def relay_server_launch(
    root: Path, *, python: str, mcp_root: Path
) -> dict[str, object]:
    """Stdio launch of the relay MCP server; argv carries a path, never the token."""

    return {
        "command": python,
        "args": [
            "-m",
            _RELAY_SERVER_MODULE,
            "--auth-file",
            str(root / CanonicalControlStore.CONTROL_DIRECTORY_NAME / RELAY_AUTH_NAME),
        ],
        "cwd": str(mcp_root),
        "env": {"PYTHONPATH": str(mcp_root)},
    }


def pi_tool_name(tool: RuntimeMcpTool | str) -> str:
    name = tool if isinstance(tool, str) else tool.name
    return f"mcp__{BACKGROUND_MCP_SERVER_NAME.replace('-', '_')}__{name}"


def redirect_temporary_files(environment: dict[str, str], root: Path) -> None:
    """Keep the CLI's temporary files inside the root that cleanup deletes."""

    temporary = root / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    for name in ("TMPDIR", "TEMP", "TMP"):
        environment[name] = str(temporary)
