"""Real AGY/Pi adapters over fake CLIs for background generations (XinyiS7/ExoCore#191)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4

from exocore_runtime.contracts import GenerationSpec, TurnRequest
from exocore_runtime.errors import ProviderAdapterError
from exocore_runtime.providers.antigravity.adapter import AntigravityAdapter
from exocore_runtime.providers.antigravity.ndjson import _project_display_tool_name
from exocore_runtime.providers.antigravity.process import (
    AgyProcessConfig,
    AgyProcessSupervisor,
)
from exocore_runtime.providers.antigravity.renderer import generation_agent_name
from exocore_runtime.providers.background import BACKGROUND_MCP_SERVER_NAME
from exocore_runtime.providers.pi.adapter import PiAdapter
from exocore_runtime.providers.pi.normalizer import project_pi_tool_name
from exocore_runtime.providers.pi.process import (
    EXOCORE_PI_EXTENSION_PATH,
    PiProcessConfig,
    PiProcessSupervisor,
)
from exocore_runtime.service import RuntimeService
from exocore_runtime.state_store import RuntimeStateStore


REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures"
TOKEN = "relay-token-canary-0123456789"
RELAY = {
    "tools_mode": "relay_only",
    "relay_url": "http://127.0.0.1:50123",
    "relay_token": TOKEN,
}
NATIVE = {**RELAY, "tools_mode": "native_and_relay"}
NONE = {"tools_mode": "none"}
PNG = bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10]) + b"original"
G045_POLICY = {
    "agent_type": "g045",
    "read_roots": (),
    "write_roots": (),
    "allow_bash": True,
    "allow_edit": True,
    "allow_write_overwrite": True,
    "allow_append": False,
}
TOOLS = tuple(
    {"name": name, "eager": False, "max_call_seconds": None}
    for name in ("memory_search", "use_collection_item")
)


class _ProviderCase(unittest.IsolatedAsyncioTestCase):
    kind = ""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.external = self.root / "external_workdir"
        self.external.mkdir()
        self.evidence = self.root / "evidence.jsonl"
        marker = self.root / "engines" / "mcp" / "servers" / "memory" / "server.py"
        marker.parent.mkdir(parents=True)
        marker.write_text("# marker\n", encoding="utf-8")
        self.store = RuntimeStateStore(self.root / "runtime.sqlite3")
        self.adapter = self.build_adapter()
        self.service = RuntimeService(self.store, {self.kind: self.adapter})

    async def asyncTearDown(self) -> None:
        await self.service.shutdown()
        self.temp.cleanup()

    async def ensure(self, background, tool_policy=None) -> object:
        binding = uuid4()
        await self.service.ensure_generation(
            binding,
            GenerationSpec(
                runtime_kind=self.kind,
                bootstrap_fingerprint="bootstrap-bg",
                system_instructions="BACKGROUND-SYSTEM",
                background_execution=background,
                tool_policy=tool_policy,
            ),
        )
        return binding

    async def run_turn(self, binding, tools, *, first=True) -> list:
        request = TurnRequest(
            request_id=uuid4(),
            user_message="prompt-canary",
            requested_model_id="gemini-3.1-pro-preview",
            requested_thinking_level="medium",
            requested_provider_model_slug=(
                "openai-codex/gpt-5.6-sol" if self.kind == "pi" else None
            ),
            bootstrap_context={} if first else None,
            runtime_mcp_tools=tools,
            ephemeral_current="background-now",
        )
        self.service.preflight_turn(binding, request)
        return [event async for event in self.service.stream_turn(binding, request)]

    def records(self) -> list[dict]:
        return [
            json.loads(line)
            for line in self.evidence.read_text(encoding="utf-8").splitlines()
        ]

    def assert_token_only_in_auth_file(self, root: Path) -> None:
        holders = [
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file() and TOKEN.encode() in path.read_bytes()
        ]
        self.assertEqual(holders, ["control/relay_auth.json"])
        self.assertNotIn(TOKEN, self.evidence.read_text(encoding="utf-8"))
        self.assertNotIn(TOKEN.encode(), self.store.path.read_bytes())

    async def run_native_with_a_draft(self, binding, root: Path) -> None:
        """Two turns of one session; a relative-path draft survives in between."""

        draft = root / "workspace" / "notes.md"
        for first in (True, False):
            events = await self.run_turn(binding, TOOLS, first=first)
            self.assertEqual(events[-1].event_type, "done")
            if first:
                draft.write_text("draft", encoding="utf-8")
        self.assertEqual(draft.read_text("utf-8"), "draft")

    async def assert_native_needs_no_external_dir(self, tool_policy=None) -> None:
        self.adapter.work_dir = None
        binding = await self.ensure(NATIVE, tool_policy)
        self.assertEqual((await self.run_turn(binding, TOOLS))[-1].event_type, "done")
        cwd = [record["cwd"] for record in self.records() if "cwd" in record][-1]
        workspace = self.generation_root(binding) / "workspace"
        self.assertEqual(Path(cwd).resolve(), workspace.resolve())

    async def assert_stages_an_original(self, binding, root: Path) -> None:
        """A background generation accepts a mid-turn original, inside its own root."""

        path = await self.adapter.stage_inspection(
            str(binding), str(uuid4()), "item-7", "image/png", PNG, guard=lambda: None
        )
        self.assertTrue(path.resolve().is_relative_to(root.resolve()))
        self.assertEqual(path.read_bytes(), PNG)

    async def assert_collected(self, binding, root: Path) -> None:
        # No generation.json: cleanup must work from the SQLite row alone.
        (root / "generation.json").unlink()
        collected = await self.service.collect_background(self.store.background_generations())
        self.assertEqual(collected, 1)
        self.assertFalse(root.exists())
        self.assertEqual(self.store.get_generation(str(binding)).status, "retired")


class AgyBackgroundTests(_ProviderCase):
    kind = "antigravity"

    def build_adapter(self, scenario: str = "normal") -> AntigravityAdapter:
        config = AgyProcessConfig(
            command_prefix=(sys.executable, str(FIXTURES / "fake_agy.py")),
            init_timeout_seconds=5.0,
            idle_timeout_seconds=5.0,
            hard_timeout_seconds=10.0,
            close_timeout_seconds=0.5,
            result_settle_seconds=0.05,
            require_official_executable=False,
            github_token="gh-token-canary",
            environment_overrides={
                "FAKE_AGY_SCENARIO": scenario,
                "FAKE_AGY_EVIDENCE": str(self.evidence),
                "FAKE_AGY_RELEASE_TAIL": str(self.root / "tail-release"),
                "PYTHONPATH": str(REPO / "src"),
            },
        )
        return AntigravityAdapter(
            self.root / "providers",
            AgyProcessSupervisor(config),
            memory_mcp_root=self.root,
            mailbox_ttl_seconds=30,
            work_dir=self.external,
        )

    def generation_root(self, binding) -> Path:
        return self.root / "providers" / str(binding).replace("-", "")

    def private_json(self, root: Path, *parts: str) -> dict:
        return json.loads(root.joinpath("profile", ".gemini", *parts).read_text("utf-8"))

    async def test_relay_only_launch_exposes_just_the_relay(self) -> None:
        binding = await self.ensure(RELAY)
        for first in (True, False):
            events = await self.run_turn(binding, TOOLS, first=first)
            self.assertEqual(events[-1].event_type, "done")
        root = self.generation_root(binding)

        spawns = [record for record in self.records() if record["kind"] == "spawn"]
        self.assertEqual(len(spawns), 1, "both turns must share one process and session")
        self.assertEqual(Path(spawns[0]["cwd"]).resolve(), (root / "workspace").resolve())
        self.assertIn("--disable-slash-commands", spawns[0]["argv"])
        self.assertFalse(spawns[0]["has_gh_token"])
        self.assertTrue((root / "tmp").is_dir())

        agent = root.joinpath(
            "profile", ".gemini", "config", "agents", generation_agent_name(str(binding)), "agent.md"
        ).read_text("utf-8")
        self.assertIn("\ntools: []\n", agent)
        self.assertIn("BACKGROUND-SYSTEM", agent)
        permissions = self.private_json(root, "antigravity-cli", "settings.json")["permissions"]
        self.assertEqual(permissions["allow"], ["mcp(exocore-background/*)"])
        for denied in ("read_file(*)", "write_file(*)", "command(*)", "read_url(*)"):
            self.assertIn(denied, permissions["deny"])
        self.assertNotIn("mcp(*)", permissions["deny"])
        servers = self.private_json(root, "config", "mcp_config.json")["mcpServers"]
        self.assertEqual(list(servers), [BACKGROUND_MCP_SERVER_NAME])
        self.assertEqual(
            servers[BACKGROUND_MCP_SERVER_NAME]["enabledTools"], [t["name"] for t in TOOLS]
        )
        self.assert_token_only_in_auth_file(root)
        await self.assert_collected(binding, root)

    def agent_tools(self, binding, root: Path) -> str:
        agent = root.joinpath(
            "profile", ".gemini", "config", "agents", generation_agent_name(str(binding)), "agent.md"
        ).read_text("utf-8")
        return agent.split("tools:")[1].split("---")[0]

    async def test_native_launch_is_the_foreground_g045_surface_plus_the_relay(self) -> None:
        foreground = await self.ensure(None)
        binding = await self.ensure(NATIVE)
        root = self.generation_root(binding)
        await self.run_native_with_a_draft(binding, root)

        spawns = [record for record in self.records() if record["kind"] == "spawn"]
        self.assertEqual(len(spawns), 1, "both turns must share one process and session")
        self.assertEqual(Path(spawns[0]["cwd"]).resolve(), (root / "workspace").resolve())
        self.assertTrue(spawns[0]["has_gh_token"])
        self.assertEqual(Path(spawns[0]["temp"]).resolve(), (root / "tmp").resolve())
        self.assertNotIn("--disable-slash-commands", spawns[0]["argv"])

        foreground_root = self.generation_root(foreground)
        self.assertIn("run_command", self.agent_tools(binding, root))
        self.assertEqual(
            self.agent_tools(binding, root), self.agent_tools(foreground, foreground_root)
        )
        settings = ("antigravity-cli", "settings.json")
        permissions = self.private_json(root, *settings)["permissions"]
        self.assertEqual(permissions["allow"], ["mcp(exocore-background/*)"])
        self.assertEqual(
            permissions["deny"],
            self.private_json(foreground_root, *settings)["permissions"]["deny"],
        )
        servers = self.private_json(root, "config", "mcp_config.json")["mcpServers"]
        self.assertEqual(list(servers), [BACKGROUND_MCP_SERVER_NAME])

        await self.assert_stages_an_original(binding, root)
        self.assert_token_only_in_auth_file(root)
        # Saved on purpose, by absolute path, outside the session.
        product = self.external / "written-by-the-wakeup.md"
        product.write_text("kept", encoding="utf-8")
        await self.assert_collected(binding, root)
        self.assertEqual(product.read_text("utf-8"), "kept")

    async def test_native_runs_without_an_external_work_dir(self) -> None:
        await self.assert_native_needs_no_external_dir()

    async def test_tool_free_launch_has_no_mcp_server(self) -> None:
        binding = await self.ensure(NONE)
        self.assertEqual((await self.run_turn(binding, ()))[-1].event_type, "done")
        root = self.generation_root(binding)
        permissions = self.private_json(root, "antigravity-cli", "settings.json")["permissions"]
        self.assertEqual(permissions["allow"], [])
        self.assertIn("mcp(*)", permissions["deny"])
        # AGY 1.6.7 warns about this namespace and the sign-in preflight then fails.
        self.assertFalse([rule for rule in permissions["deny"] if rule.startswith("unsandboxed")])
        self.assertEqual(self.private_json(root, "config", "mcp_config.json"), {"mcpServers": {}})
        self.assertFalse((root / "control" / "relay_auth.json").exists())

    async def test_failure_evidence_has_no_body(self) -> None:
        self.service.providers[self.kind] = self.build_adapter("answer_error_exhausted_synthetic")
        binding = await self.ensure(NONE)
        events = await self.run_turn(binding, ())
        self.assertEqual(events[-1].event_type, "error")
        files = list((self.root / "diagnostics").rglob("*.json"))
        self.assertEqual(len(files), 1)
        evidence = json.loads(files[0].read_text("utf-8"))
        self.assertTrue(evidence["error_code"])
        self.assertIsNone(evidence["provider_error"])
        self.assertEqual(evidence["stderr_lines"], [])
        self.assertNotIn("raw_text", files[0].read_text("utf-8"))

    async def test_a_changed_mode_on_disk_is_refused(self) -> None:
        binding = await self.ensure(NONE)
        root = self.generation_root(binding)
        (root / "control" / "background_execution.json").write_text(
            '{"tools_mode": "relay_only"}', encoding="utf-8"
        )
        (root / "control" / "relay_auth.json").write_text(
            json.dumps({key: RELAY[key] for key in ("relay_url", "relay_token")}),
            encoding="utf-8",
        )
        events = await self.run_turn(binding, TOOLS)
        self.assertEqual(events[-1].payload["code"], "background_identity_mismatch")

    def test_tool_names_are_projected_from_the_background_server(self) -> None:
        active = frozenset({"memory_search"})
        for name, info in (
            ("mcp_exocore-background_memory_search", None),
            (
                "call_mcp_tool",
                {"parameters": {"ServerName": "exocore-background", "ToolName": "memory_search"}},
            ),
        ):
            self.assertEqual(
                _project_display_tool_name(name, info, active, BACKGROUND_MCP_SERVER_NAME),
                "memory_search",
            )
            self.assertEqual(_project_display_tool_name(name, info, active), name)


class PiBackgroundTests(_ProviderCase):
    kind = "pi"

    def build_adapter(self) -> PiAdapter:
        config = PiProcessConfig(
            command_prefix=(sys.executable, str(FIXTURES / "fake_pi.py")),
            extra_extensions=("C:/ext/pi-commandcode-provider/index.ts", "C:/ext/gemini-search.ts"),
            init_timeout_seconds=5.0,
            idle_timeout_seconds=5.0,
            hard_timeout_seconds=10.0,
            close_timeout_seconds=1.0,
            cancel_settle_seconds=1.0,
            environment_overrides={
                "PYTHONPATH": str(REPO / "src"),
                "FAKE_PI_RECORD_PATH": str(self.evidence),
            },
        )
        return PiAdapter(
            self.root / "providers",
            PiProcessSupervisor(config),
            memory_mcp_root=self.root,
            mailbox_ttl_seconds=30,
            work_dir=self.external,
        )

    def generation_root(self, binding) -> Path:
        return self.root / "providers" / "pi" / str(binding).replace("-", "")

    def extensions(self, argv: list[str]) -> list[str]:
        return [argv[i + 1] for i, item in enumerate(argv) if item == "-e"]

    async def test_relay_only_launch_exposes_just_the_relay(self) -> None:
        binding = await self.ensure(RELAY)
        for first in (True, False):
            events = await self.run_turn(binding, TOOLS, first=first)
            self.assertEqual(events[-1].event_type, "done")
        root = self.generation_root(binding)

        spawns = [record for record in self.records() if "argv" in record]
        self.assertEqual(len(spawns), 1, "both turns must share one process and session")
        argv = spawns[0]["argv"]
        self.assertEqual(Path(spawns[0]["cwd"]).resolve(), (root / "workspace").resolve())
        self.assertIn("--no-builtin-tools", argv)
        self.assertEqual(
            argv[argv.index("--tools") + 1],
            "mcp__exocore_background__memory_search,mcp__exocore_background__use_collection_item",
        )
        self.assertEqual(
            self.extensions(argv),
            [str(EXOCORE_PI_EXTENSION_PATH), "C:/ext/pi-commandcode-provider/index.ts"],
        )
        self.assertIsNone(spawns[0]["active_turn_roots_path"])
        self.assertFalse((root / "active_turn_ro_roots.json").exists())
        server = json.loads((root / "mcp_config.json").read_text("utf-8"))["servers"][0]
        self.assertEqual(server["name"], BACKGROUND_MCP_SERVER_NAME)
        self.assertEqual(set(server["config"]["toolExposure"].values()), {"direct"})
        self.assert_token_only_in_auth_file(root)
        await self.assert_collected(binding, root)

    async def test_native_launch_is_the_foreground_g045_surface_plus_the_relay(self) -> None:
        foreground = await self.ensure(None, G045_POLICY)
        self.assertEqual((await self.run_turn(foreground, TOOLS))[-1].event_type, "done")
        binding = await self.ensure(NATIVE, G045_POLICY)
        root = self.generation_root(binding)
        await self.run_native_with_a_draft(binding, root)

        front, *spawns = [record for record in self.records() if "argv" in record]
        self.assertEqual(len(spawns), 1, "both turns must share one process and session")
        self.assertEqual(Path(spawns[0]["cwd"]).resolve(), (root / "workspace").resolve())
        self.assertEqual(self.extensions(spawns[0]["argv"]), self.extensions(front["argv"]))
        self.assertNotIn("--no-builtin-tools", spawns[0]["argv"])

        def tools(record) -> list[str]:
            return record["argv"][record["argv"].index("--tools") + 1].split(",")

        native = [name for name in tools(front) if not name.startswith("mcp__")]
        self.assertIn("bash", native)
        self.assertIn("web_search", native)
        self.assertEqual(
            tools(spawns[0]),
            [
                *native,
                "mcp__exocore_background__memory_search",
                "mcp__exocore_background__use_collection_item",
            ],
        )
        self.assertEqual(
            json.loads(Path(spawns[0]["permissions_path"]).read_text("utf-8")),
            json.loads(Path(front["permissions_path"]).read_text("utf-8")),
        )
        self.assertEqual(
            Path(spawns[0]["active_turn_roots_path"]), root / "active_turn_ro_roots.json"
        )
        await self.assert_stages_an_original(binding, root)
        self.assert_token_only_in_auth_file(root)
        # Saved on purpose, by absolute path, outside the session.
        product = self.external / "written-by-the-wakeup.md"
        product.write_text("kept", encoding="utf-8")
        await self.assert_collected(binding, root)
        self.assertEqual(product.read_text("utf-8"), "kept")

    async def test_native_runs_without_an_external_work_dir(self) -> None:
        await self.assert_native_needs_no_external_dir(G045_POLICY)

    async def test_a_changed_native_policy_on_disk_is_refused(self) -> None:
        binding = await self.ensure(NATIVE, G045_POLICY)
        path = self.generation_root(binding) / "control" / "tool_policy.json"
        policy = json.loads(path.read_text("utf-8"))
        path.write_text(
            json.dumps(
                {**policy, "allow_append": True},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        events = await self.run_turn(binding, TOOLS)
        self.assertEqual(events[-1].payload["code"], "background_identity_mismatch")

    async def test_tool_free_launch_disables_every_tool(self) -> None:
        binding = await self.ensure(NONE)
        self.assertEqual((await self.run_turn(binding, ()))[-1].event_type, "done")
        spawn = next(record for record in self.records() if "argv" in record)
        self.assertIn("--no-tools", spawn["argv"])
        self.assertNotIn("--tools", spawn["argv"])
        self.assertIsNone(spawn["mcp_config_path"])

    async def test_foreground_without_a_policy_is_still_refused(self) -> None:
        with self.assertRaises(ProviderAdapterError) as caught:
            await self.ensure(None)
        self.assertEqual(caught.exception.code, "pi_tool_policy_required")

    def test_tool_names_are_projected_from_the_background_server(self) -> None:
        name = "mcp__exocore_background__memory_search"
        active = frozenset({"memory_search"})
        self.assertEqual(
            project_pi_tool_name(name, active, BACKGROUND_MCP_SERVER_NAME), "memory_search"
        )
        self.assertEqual(project_pi_tool_name(name, active), name)

    @unittest.skipIf(shutil.which("node") is None, "node executable not available")
    def test_gate_loads_the_background_allowlist_and_refuses_it_as_foreground(self) -> None:
        gate = EXOCORE_PI_EXTENSION_PATH.with_name("exocore_policy_gate.ts").as_uri()
        policy = self.root / "permissions.json"
        policy.write_text(
            json.dumps({"mode": "background", "allowed_tools": ["mcp__exocore_background__a"]}),
            encoding="utf-8",
        )
        foreground = self.root / "foreground.json"
        foreground.write_text(json.dumps({"agent_type": "g045"}), encoding="utf-8")
        script = self.root / "check.mjs"
        script.write_text(
            f"""
import assert from "node:assert/strict";
const mod = await import({json.dumps(gate)});
const [background, foreground] = process.argv.slice(2);
assert.deepEqual([...mod.loadBackgroundAllowedTools(background)], ["mcp__exocore_background__a"]);
assert.equal(mod.loadBackgroundAllowedTools(foreground), null);
assert.throws(() => mod.loadPolicyStrict(background));
""",
            encoding="utf-8",
        )
        result = subprocess.run(
            [shutil.which("node"), str(script), str(policy), str(foreground)],
            capture_output=True,
            text=True,
            timeout=30,
            env={**os.environ, "NODE_NO_WARNINGS": "1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
