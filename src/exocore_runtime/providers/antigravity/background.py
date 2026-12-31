"""AGY launch artifacts of background generations (XinyiS7/ExoCore#191).

A background agent has no native tool at all. ``tools: []`` together with
``excludeDefaultComponents`` is the documented way to opt out of the CLI's
built-in surface, and the deny list closes every permission namespace behind it.
Verified on a real AGY 1.6.7 turn: the PreInvocation mailbox hook still runs and
``manage_task`` is the one native tool that stays (with an MCP server also
``list_resources`` / ``read_resource``). MCP images reach the model, audio does not.
"""

from __future__ import annotations

from pathlib import Path

from exocore_runtime.contracts import RuntimeMcpTool
from exocore_runtime.providers.antigravity.renderer import (
    CHROME_DEVTOOLS_MCP_DENIES,
    PROJECT_RULES_HEADING,
)
from exocore_runtime.providers.background import (
    BACKGROUND_MCP_SERVER_NAME,
    BackgroundPolicy,
    relay_server_launch,
)


# AGY 1.6.7 rejects ``unsandboxed(...)`` rules with a stderr warning, and any
# stderr fails the ``/quota`` sign-in preflight.
BACKGROUND_NATIVE_DENIES = (
    "read_file(*)",
    "write_file(*)",
    "command(*)",
    "read_url(*)",
    "execute_url(*)",
    *CHROME_DEVTOOLS_MCP_DENIES,
)


def render_background_agent_markdown(
    agent_name: str,
    system_instructions: str,
    project_rules: str | None,
    *,
    allow_native_read_file: bool = False,
) -> str:
    # The agent tool id is ``view_file``; its permission namespace is ``read_file``.
    tools = "[view_file]" if allow_native_read_file else "[]"
    body = system_instructions.strip()
    if project_rules is not None:
        body += f"\n\n{PROJECT_RULES_HEADING}\n\n{project_rules}"
    return (
        "---\n"
        f"name: {agent_name}\n"
        "description: ExoCore generation-private background agent.\n"
        f"tools: {tools}\n"
        "excludeDefaultComponents: true\n"
        "---\n"
        f"{body}\n"
    )


def background_settings(policy: BackgroundPolicy) -> dict[str, object]:
    allow = [f"mcp({BACKGROUND_MCP_SERVER_NAME}/*)"] if policy.has_tools else []
    deny = list(BACKGROUND_NATIVE_DENIES)
    if not policy.has_tools:
        deny.append("mcp(*)")
    if policy.allow_native_read_file:
        deny.remove("read_file(*)")
        allow.append("read_file(*)")
    return {
        "modelProvider": "account_default",
        "permissions": {"allow": allow, "deny": deny},
    }


def background_mcp_config(
    policy: BackgroundPolicy,
    root: Path,
    manifest: tuple[RuntimeMcpTool, ...],
    *,
    python: str,
    mcp_root: Path,
) -> dict[str, object]:
    if not policy.has_tools:
        return {"mcpServers": {}}
    return {
        "mcpServers": {
            BACKGROUND_MCP_SERVER_NAME: {
                **relay_server_launch(root, python=python, mcp_root=mcp_root),
                "enabledTools": [tool.name for tool in manifest],
                "tools": {tool.name: {"eager": True} for tool in manifest},
            }
        }
    }
