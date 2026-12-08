"""Integration tests for Issue #153 MUST-1 (AGY standard narrowing) and MUST-2 (durable recovery)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

from exocore_runtime.contracts import (
    GenerationSpec,
    PathAliasRoot,
    RuntimeMcpTool,
    RuntimeToolPolicy,
    TurnRequest,
)
from exocore_runtime.errors import ProviderAdapterError
from exocore_runtime.providers.antigravity.adapter import AntigravityAdapter
from exocore_runtime.providers.antigravity.process import (
    AgyProcessConfig,
    AgyProcessSupervisor,
)
from exocore_runtime.providers.antigravity.renderer import (
    AGENT_TOOLS,
    DENY_POLICY,
    STANDARD_AGY_AGENT_TOOLS,
    STANDARD_AGY_DENY_POLICY,
    generation_agent_name,
)
from exocore_runtime.service import RuntimeService
from exocore_runtime.state_store import RuntimeStateStore


STANDARD_MCP_MANIFEST = (
    RuntimeMcpTool(name="memory_op", eager=True, max_call_seconds=None),
    RuntimeMcpTool(name="memory_search", eager=True, max_call_seconds=None),
    RuntimeMcpTool(name="use_skill", eager=False, max_call_seconds=None),
)


class AgyStandardToolPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_path = self.root / "runtime.sqlite3"
        self.data_root = self.root / "providers"
        self.external_work_dir = self.root / "external_agy_workdir"
        self.external_work_dir.mkdir(parents=True)
        self.personal_root = self.root / "Agent_3"
        self.agora_root = self.root / "Agora"
        self.personal_root.mkdir(parents=True)
        self.agora_root.mkdir(parents=True)
        self.evidence_path = self.root / "fixture-evidence.jsonl"
        memory_server_marker = (
            self.root / "engines" / "mcp" / "servers" / "memory" / "server.py"
        )
        memory_server_marker.parent.mkdir(parents=True)
        memory_server_marker.write_text("# test Memory MCP marker\n", encoding="utf-8")
        self.services: list[RuntimeService] = []

    async def asyncTearDown(self) -> None:
        for service in reversed(self.services):
            try:
                await service.shutdown()
            except ProviderAdapterError:
                pass
        self.temp.cleanup()

    def build_service(
        self,
        *,
        conversation_id: str = "11111111-2222-3333-4444-555555555555",
    ) -> tuple[RuntimeService, AntigravityAdapter]:
        fixture = Path(__file__).resolve().parents[1] / "fixtures" / "fake_agy.py"
        environment = {
            "FAKE_AGY_SCENARIO": "normal",
            "FAKE_AGY_EVIDENCE": str(self.evidence_path),
            "FAKE_AGY_CONVERSATION": conversation_id,
            "FAKE_AGY_RELEASE_TAIL": str(self.root / "tail-release"),
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        }
        process_config = AgyProcessConfig(
            command_prefix=(sys.executable, str(fixture)),
            init_timeout_seconds=1.0,
            idle_timeout_seconds=1.0,
            hard_timeout_seconds=5.0,
            close_timeout_seconds=0.5,
            result_settle_seconds=0.05,
            require_official_executable=False,
            environment_overrides=environment,
        )
        adapter = AntigravityAdapter(
            self.data_root,
            AgyProcessSupervisor(process_config),
            memory_mcp_root=self.root,
            mailbox_ttl_seconds=30,
            work_dir=self.external_work_dir,
        )
        service = RuntimeService(
            RuntimeStateStore(self.state_path),
            {"antigravity": adapter},
        )
        self.services.append(service)
        return service, adapter

    def _standard_policy(self) -> RuntimeToolPolicy:
        return RuntimeToolPolicy(
            agent_type="standard",
            read_roots=(
                PathAliasRoot(alias="personal", root=str(self.personal_root)),
                PathAliasRoot(alias="agora", root=str(self.agora_root)),
            ),
            write_roots=(PathAliasRoot(alias="agora", root=str(self.agora_root)),),
            allow_bash=False,
            allow_edit=False,
            allow_write_overwrite=False,
            allow_append=True,
        )

    def _standard_spec(self) -> GenerationSpec:
        return GenerationSpec(
            runtime_kind="antigravity",
            bootstrap_fingerprint="bootstrap-std-agy-1",
            system_instructions="STANDARD-AGY-INSTRUCTIONS",
            project_rules=None,
            tool_policy=self._standard_policy(),
        )

    def _legacy_g045_spec(self) -> GenerationSpec:
        return GenerationSpec(
            runtime_kind="antigravity",
            bootstrap_fingerprint="bootstrap-g045-agy-1",
            system_instructions="G045-AGY-INSTRUCTIONS",
            project_rules=None,
            tool_policy=None,
        )

    def _generation_root(self, binding_id) -> Path:
        return self.data_root / str(binding_id).replace("-", "").lower()

    async def _run_turn(self, service: RuntimeService, binding_id, *, first: bool):
        request = TurnRequest(
            request_id=uuid4(),
            user_message="hello-turn",
            requested_model_id="gemini-3.1-pro-preview",
            requested_thinking_level="medium",
            bootstrap_context={"continuity_anchor": "first"} if first else None,
            runtime_mcp_tools=STANDARD_MCP_MANIFEST,
        )
        events = []
        async for event in service.stream_turn(binding_id, request):
            events.append(event)
        return events

    async def test_standard_agy_narrowed_tools_deny_policy_and_private_cwd(self) -> None:
        service, _adapter = self.build_service()
        binding_id = uuid4()
        await service.ensure_generation(binding_id, self._standard_spec())
        events = await self._run_turn(service, binding_id, first=True)
        self.assertEqual(events[-1].event_type, "done")

        gen_root = self._generation_root(binding_id)
        agent_name = generation_agent_name(str(binding_id))
        agent_md = (
            gen_root / "profile" / ".gemini" / "config" / "agents" / agent_name / "agent.md"
        ).read_text(encoding="utf-8")
        for tool in STANDARD_AGY_AGENT_TOOLS:
            self.assertIn(f"  - {tool}\n", agent_md)
        for forbidden in ("run_command", "write_to_file", "view_file", "generate_image"):
            self.assertNotIn(forbidden, agent_md)

        settings_json = json.loads(
            (gen_root / "profile" / ".gemini" / "antigravity-cli" / "settings.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(settings_json["permissions"]["deny"], list(STANDARD_AGY_DENY_POLICY))
        for denied in ("read_file(*)", "write_file(*)", "command(*)"):
            self.assertIn(denied, settings_json["permissions"]["deny"])

        # Evidence proves the spawned AGY process ran in <gen_root>/workspace, NOT external_work_dir.
        evidence_lines = [
            json.loads(line)
            for line in self.evidence_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        spawn_records = [rec for rec in evidence_lines if "cwd" in rec]
        self.assertTrue(spawn_records)
        actual_cwd = Path(spawn_records[-1]["cwd"]).resolve()
        self.assertEqual(actual_cwd, (gen_root / "workspace").resolve())
        self.assertNotEqual(actual_cwd, self.external_work_dir.resolve())

    async def test_g045_agy_keeps_full_tools_original_deny_and_external_workdir(self) -> None:
        service, _adapter = self.build_service()
        binding_id = uuid4()
        await service.ensure_generation(binding_id, self._legacy_g045_spec())
        events = await self._run_turn(service, binding_id, first=True)
        self.assertEqual(events[-1].event_type, "done")

        gen_root = self._generation_root(binding_id)
        agent_name = generation_agent_name(str(binding_id))
        agent_md = (
            gen_root / "profile" / ".gemini" / "config" / "agents" / agent_name / "agent.md"
        ).read_text(encoding="utf-8")
        for tool in AGENT_TOOLS:
            self.assertIn(f"  - {tool}\n", agent_md)

        settings_json = json.loads(
            (gen_root / "profile" / ".gemini" / "antigravity-cli" / "settings.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(settings_json["permissions"]["deny"], list(DENY_POLICY))
        evidence_lines = [
            json.loads(line)
            for line in self.evidence_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        spawn_records = [rec for rec in evidence_lines if "cwd" in rec]
        self.assertEqual(Path(spawn_records[-1]["cwd"]).resolve(), self.external_work_dir.resolve())

    async def test_legacy_absent_metadata_upgrades_without_rotating_identity(self) -> None:
        service1, _ = self.build_service()
        binding_id = uuid4()
        await service1.ensure_generation(binding_id, self._legacy_g045_spec())
        first_events = await self._run_turn(service1, binding_id, first=True)
        self.assertEqual(first_events[-1].event_type, "done")
        await service1.shutdown()

        # Simulate pre-#153 generation.json lacking tool_policy_present key.
        gen_root = self._generation_root(binding_id)
        meta_path = gen_root / "generation.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        original_identity = meta["identity_hash"]
        meta.pop("tool_policy_present", None)
        meta.pop("tool_policy_sha256", None)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        service2, _ = self.build_service()
        second_events = await self._run_turn(service2, binding_id, first=False)
        self.assertEqual(second_events[-1].event_type, "done")
        upgraded = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertIs(upgraded["tool_policy_present"], False)
        self.assertEqual(upgraded["identity_hash"], original_identity)

    async def test_standard_tool_policy_tamper_delete_and_rebuild_fail_closed(self) -> None:
        # 1. Missing control/tool_policy.json fails closed on restart.
        service1, _ = self.build_service()
        b1 = uuid4()
        await service1.ensure_generation(b1, self._standard_spec())
        self.assertEqual((await self._run_turn(service1, b1, first=True))[-1].event_type, "done")
        await service1.shutdown()

        root1 = self._generation_root(b1)
        (root1 / "control" / "tool_policy.json").unlink()
        service2, adapter2 = self.build_service()
        events_missing = await self._run_turn(service2, b1, first=False)
        self.assertEqual(events_missing[-1].event_type, "error")
        self.assertEqual(events_missing[-1].payload["code"], "agy_control_backing_missing")
        self.assertEqual(events_missing[-1].terminal_status, "failed")
        with self.assertRaises(ProviderAdapterError) as ctx_missing:
            adapter2._load_layout(
                service2.store.get_generation(str(b1)),
                adapter2.resolve_execution("gemini-3.1-pro-preview", "medium").process_options.model_copy(
                    update={"mcp_manifest_sha256": "0" * 64}
                ),
                STANDARD_MCP_MANIFEST,
            )
        # Validate fail-closed fatal_generation on the direct canonical read too.
        with self.assertRaises(ProviderAdapterError) as ctx_fatal:
            adapter2._canonical_tool_policy(root1, json.loads((root1 / "generation.json").read_text(encoding="utf-8")))
        self.assertTrue(ctx_fatal.exception.fatal_generation)

        # 2. Tampering control/tool_policy.json (e.g. escalating to g045) fails closed.
        await service2.shutdown()
        service2b, _ = self.build_service(conversation_id="22222222-2222-3333-4444-555555555555")
        b2 = uuid4()
        await service2b.ensure_generation(b2, self._standard_spec())
        self.assertEqual((await self._run_turn(service2b, b2, first=True))[-1].event_type, "done")
        await service2b.shutdown()

        root2 = self._generation_root(b2)
        escalated = {
            "agent_type": "g045",
            "allow_append": False,
            "allow_bash": True,
            "allow_edit": True,
            "allow_write_overwrite": True,
            "read_roots": [],
            "write_roots": [],
        }
        (root2 / "control" / "tool_policy.json").write_text(
            json.dumps(escalated, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        service3, _ = self.build_service(conversation_id="22222222-2222-3333-4444-555555555555")
        events_tamper = await self._run_turn(service3, b2, first=False)
        self.assertEqual(events_tamper[-1].event_type, "error")
        self.assertEqual(events_tamper[-1].terminal_status, "failed")
        self.assertIn(
            events_tamper[-1].payload["code"],
            {"agy_custom_agent_invalid", "agy_artifact_identity_mismatch"},
        )
        await service3.shutdown()

        # 3. Missing generation.json rebuilds cleanly when control/tool_policy.json is intact,
        #    and fails closed when control/tool_policy.json was deleted.
        service3b, _ = self.build_service(conversation_id="33333333-2222-3333-4444-555555555555")
        b3 = uuid4()
        await service3b.ensure_generation(b3, self._standard_spec())
        self.assertEqual((await self._run_turn(service3b, b3, first=True))[-1].event_type, "done")
        await service3b.shutdown()

        root3 = self._generation_root(b3)
        (root3 / "generation.json").unlink()
        service4, _ = self.build_service(conversation_id="33333333-2222-3333-4444-555555555555")
        events_rebuilt = await self._run_turn(service4, b3, first=False)
        self.assertEqual(events_rebuilt[-1].event_type, "done")
        rebuilt_meta = json.loads((root3 / "generation.json").read_text(encoding="utf-8"))
        self.assertIs(rebuilt_meta["tool_policy_present"], True)
        await service4.shutdown()

        # Now delete BOTH generation.json AND control/tool_policy.json -> MUST fail closed.
        (root3 / "generation.json").unlink()
        (root3 / "control" / "tool_policy.json").unlink()
        service5, adapter5 = self.build_service(conversation_id="33333333-2222-3333-4444-555555555555")
        events_both_missing = await self._run_turn(service5, b3, first=False)
        self.assertEqual(events_both_missing[-1].event_type, "error")
        self.assertEqual(events_both_missing[-1].terminal_status, "failed")
        with self.assertRaises(ProviderAdapterError) as ctx_rebuild:
            adapter5._rebuild_missing_metadata(root3, service5.store.get_generation(str(b3)))
        self.assertTrue(ctx_rebuild.exception.fatal_generation)


if __name__ == "__main__":
    unittest.main()
