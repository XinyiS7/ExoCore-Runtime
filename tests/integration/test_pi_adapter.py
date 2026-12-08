"""Integration tests for Issue #153 PiAdapter, durable recovery, policy gate, and live Pi smoke."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from exocore_runtime.contracts import (
    AttachmentManifest,
    GenerationSpec,
    PathAliasRoot,
    RuntimeMcpTool,
    RuntimeToolPolicy,
    TurnRequest,
)
from exocore_runtime.errors import (
    GeneratedArtifactUnavailableError,
    InvalidRequestError,
    ProviderAdapterError,
)
from exocore_runtime.providers.ephemeral_mailbox import EphemeralMailbox
from exocore_runtime.providers.pi.adapter import PiAdapter
from exocore_runtime.providers.pi.process import (
    EXOCORE_PI_EXTENSION_PATH,
    PiProcessConfig,
    PiProcessSupervisor,
)
from exocore_runtime.service import RuntimeService
from exocore_runtime.state_store import RuntimeStateStore


STANDARD_MCP_MANIFEST = (
    RuntimeMcpTool(name="memory_op", eager=True, max_call_seconds=None),
    RuntimeMcpTool(name="memory_search", eager=True, max_call_seconds=None),
    RuntimeMcpTool(name="use_skill", eager=False, max_call_seconds=None),
)

VALID_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc```\x00\x00\x00\x04\x00\x01\xf6\x178U"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class PiAdapterIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_path = self.root / "runtime.sqlite3"
        self.data_root = self.root / "providers"
        self.external_work_dir = self.root / "external_pi_workdir"
        self.external_work_dir.mkdir(parents=True)
        self.personal_root = self.root / "Agent_3"
        self.agora_root = self.root / "Agora"
        self.personal_root.mkdir(parents=True)
        self.agora_root.mkdir(parents=True)
        self.record_path = self.root / "fake-pi-records.jsonl"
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
        extra_env: dict[str, str] | None = None,
    ) -> tuple[RuntimeService, PiAdapter]:
        fixture = Path(__file__).resolve().parents[1] / "fixtures" / "fake_pi.py"
        env = {
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            "FAKE_PI_RECORD_PATH": str(self.record_path),
            **(extra_env or {}),
        }
        config = PiProcessConfig(
            command_prefix=(sys.executable, str(fixture)),
            init_timeout_seconds=3.0,
            idle_timeout_seconds=3.0,
            hard_timeout_seconds=10.0,
            close_timeout_seconds=1.0,
            cancel_settle_seconds=1.0,
            environment_overrides=env,
        )
        adapter = PiAdapter(
            self.data_root,
            PiProcessSupervisor(config),
            memory_mcp_root=self.root,
            mailbox_ttl_seconds=30,
            work_dir=self.external_work_dir,
        )
        service = RuntimeService(
            RuntimeStateStore(self.state_path),
            {"pi": adapter},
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

    def _g045_policy(self) -> RuntimeToolPolicy:
        return RuntimeToolPolicy(
            agent_type="g045",
            read_roots=(),
            write_roots=(),
            allow_bash=True,
            allow_edit=True,
            allow_write_overwrite=True,
            allow_append=False,
        )

    def _pi_spec(self, policy: RuntimeToolPolicy | None) -> GenerationSpec:
        return GenerationSpec(
            runtime_kind="pi",
            bootstrap_fingerprint="bootstrap-pi-1",
            system_instructions="PI-SYSTEM-INSTRUCTIONS",
            project_rules="## Pi Rules\nStay tidy.",
            tool_policy=policy,
        )

    def _gen_root(self, binding_id) -> Path:
        return self.data_root / "pi" / str(binding_id).replace("-", "").lower()

    async def _run_turn(
        self,
        service: RuntimeService,
        binding_id,
        *,
        first: bool,
        slug: str = "openai-codex/gpt-5.6-sol",
        attachments: tuple[AttachmentManifest, ...] = (),
        request_id=None,
    ):
        req = TurnRequest(
            request_id=request_id or uuid4(),
            user_message="hello-pi",
            requested_model_id="gpt-5.6-sol",
            requested_thinking_level="high",
            requested_provider_model_slug=slug,
            bootstrap_context={"continuity_anchor": "first"} if first else None,
            runtime_mcp_tools=STANDARD_MCP_MANIFEST,
            attachments=attachments,
            ephemeral_current="ephemeral-hot-injection",
        )
        events = []
        async for ev in service.stream_turn(binding_id, req):
            events.append(ev)
        return events

    async def test_pi_requires_explicit_tool_policy(self) -> None:
        service, _ = self.build_service()
        with self.assertRaises(ProviderAdapterError) as ctx:
            await service.ensure_generation(uuid4(), self._pi_spec(None))
        self.assertEqual(ctx.exception.code, "pi_tool_policy_required")

    async def test_pi_turn_strict_resume_standard_cwd_tools_and_g045_workdir(self) -> None:
        # 1. Standard Pi: private cwd, narrowed --tools (no bash/edit), strict --session on restart.
        service1, adapter1 = self.build_service()
        b_std = uuid4()
        await service1.ensure_generation(b_std, self._pi_spec(self._standard_policy()))
        ev1 = await self._run_turn(service1, b_std, first=True)
        self.assertEqual(ev1[-1].event_type, "done")
        types = [e.event_type for e in ev1]
        self.assertIn("thinking_delta", types)
        self.assertIn("content_delta", types)
        self.assertIn("usage", types)
        tool_events = [e for e in ev1 if e.event_type == "lifecycle" and e.payload.get("category") == "provider_tool"]
        self.assertEqual(tool_events[0].payload["tool_name"], "memory_search")
        self.assertNotIn("secret_arg", json.dumps(tool_events[0].payload))

        with self.assertRaises(GeneratedArtifactUnavailableError):
            await adapter1.read_generated_artifact(str(b_std), "a" * 32)

        await service1.shutdown()

        # Restart and verify strict resume passes `--session <session_file>`.
        service2, _ = self.build_service()
        ev2 = await self._run_turn(service2, b_std, first=False)
        self.assertEqual(ev2[-1].event_type, "done")

        records = [
            json.loads(line)
            for line in self.record_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        spawn_records = [r for r in records if "argv" in r]
        self.assertEqual(len(spawn_records), 2)
        gen_root = self._gen_root(b_std)
        self.assertEqual(Path(spawn_records[0]["cwd"]).resolve(), (gen_root / "workspace").resolve())
        self.assertNotEqual(Path(spawn_records[0]["cwd"]).resolve(), self.external_work_dir.resolve())
        tools_idx = spawn_records[0]["argv"].index("--tools")
        std_tools = spawn_records[0]["argv"][tools_idx + 1].split(",")
        self.assertNotIn("bash", std_tools)
        self.assertNotIn("edit", std_tools)
        self.assertIn("append", std_tools)
        self.assertIn("mcp__exocore_memory__*", std_tools)
        self.assertIn("--session-dir", spawn_records[0]["argv"])
        self.assertIn("--session", spawn_records[1]["argv"])
        self.assertNotIn("--session-dir", spawn_records[1]["argv"])

        # 2. g045 Pi: keeps external pi_work_dir and full tools including bash & edit.
        b_g045 = uuid4()
        await service2.ensure_generation(b_g045, self._pi_spec(self._g045_policy()))
        ev_g = await self._run_turn(service2, b_g045, first=True)
        self.assertEqual(ev_g[-1].event_type, "done")
        records = [
            json.loads(line)
            for line in self.record_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        g_rec = [r for r in records if "argv" in r][-1]
        self.assertEqual(Path(g_rec["cwd"]).resolve(), self.external_work_dir.resolve())
        g_tools = g_rec["argv"][g_rec["argv"].index("--tools") + 1].split(",")
        self.assertIn("bash", g_tools)
        self.assertIn("edit", g_tools)

    async def test_pi_rejects_audio_attachments_and_stages_image_text_with_logical_alias(self) -> None:
        service, _ = self.build_service()
        binding_id = uuid4()
        await service.ensure_generation(binding_id, self._pi_spec(self._standard_policy()))

        # Audio attachment -> 422 fail-closed at preflight_turn before streaming starts.
        audio_req_id = uuid4()
        audio_bytes = b"RIFF0000WAVEfmt "
        await service.stage_attachment(binding_id, audio_req_id, "att-1", audio_bytes)
        audio_manifest = AttachmentManifest(
            artifact_id="att-1",
            display_name="voice.wav",
            mime_type="audio/wav",
            size=len(audio_bytes),
            sha256=hashlib.sha256(audio_bytes).hexdigest(),
        )
        audio_turn = TurnRequest(
            request_id=audio_req_id,
            user_message="voice note",
            requested_model_id="gpt-5.6-sol",
            requested_thinking_level="high",
            requested_provider_model_slug="openai-codex/gpt-5.6-sol",
            bootstrap_context={"continuity_anchor": "audio-reject"},
            runtime_mcp_tools=STANDARD_MCP_MANIFEST,
            attachments=(audio_manifest,),
        )
        with self.assertRaises(InvalidRequestError):
            service.preflight_turn(binding_id, audio_turn)
        with self.assertRaises(InvalidRequestError):
            await service.stage_inspection(
                binding_id, audio_req_id, "item-1", "audio/wav", audio_bytes
            )

        # Valid PNG image + text attachment succeed; standard mode never leaks host path.
        ok_req_id = uuid4()
        txt_bytes = b"hello note"
        await service.stage_attachment(binding_id, ok_req_id, "att-2", VALID_PNG)
        await service.stage_attachment(binding_id, ok_req_id, "att-3", txt_bytes)
        manifests = (
            AttachmentManifest(
                artifact_id="att-2",
                display_name="shot.png",
                mime_type="image/png",
                size=len(VALID_PNG),
                sha256=hashlib.sha256(VALID_PNG).hexdigest(),
            ),
            AttachmentManifest(
                artifact_id="att-3",
                display_name="memo.txt",
                mime_type="text/plain",
                size=len(txt_bytes),
                sha256=hashlib.sha256(txt_bytes).hexdigest(),
            ),
        )
        events = await self._run_turn(
            service,
            binding_id,
            first=True,
            attachments=manifests,
            request_id=ok_req_id,
        )
        self.assertEqual(events[-1].event_type, "done")
        content = "".join(e.payload["text"] for e in events if e.event_type == "content_delta")
        self.assertIn("images=1", content)
        # Active turn roots file cleaned up after turn ends.
        self.assertFalse((self._gen_root(binding_id) / "active_turn_ro_roots.json").exists())

    async def test_pi_model_unavailable_fails_closed_without_fallback(self) -> None:
        service, _ = self.build_service(
            extra_env={
                "FAKE_PI_AVAILABLE_MODELS": json.dumps(
                    [{"provider": "openai-codex", "id": "other-model"}]
                )
            }
        )
        binding_id = uuid4()
        await service.ensure_generation(binding_id, self._pi_spec(self._standard_policy()))
        events = await self._run_turn(service, binding_id, first=True)
        self.assertEqual(events[-1].event_type, "error")
        self.assertEqual(events[-1].payload["code"], "frozen_execution_unavailable")

    async def test_pi_durable_recovery_tamper_fails_closed_and_permissions_self_heals(self) -> None:
        service1, _ = self.build_service()
        b1 = uuid4()
        await service1.ensure_generation(b1, self._pi_spec(self._standard_policy()))
        self.assertEqual((await self._run_turn(service1, b1, first=True))[-1].event_type, "done")
        await service1.shutdown()

        gen_root = self._gen_root(b1)
        canonical_policy_bytes = (gen_root / "control" / "tool_policy.json").read_bytes()

        # 1. Deleting or corrupting permissions.json while control/tool_policy.json is intact -> self-heals!
        (gen_root / "permissions.json").unlink()
        service2, _ = self.build_service()
        self.assertEqual((await self._run_turn(service2, b1, first=False))[-1].event_type, "done")
        self.assertEqual((gen_root / "permissions.json").read_bytes(), canonical_policy_bytes)
        await service2.shutdown()

        # 2. Missing generation.json rebuilds cleanly when control/tool_policy.json is intact.
        (gen_root / "generation.json").unlink()
        service3, _ = self.build_service()
        self.assertEqual((await self._run_turn(service3, b1, first=False))[-1].event_type, "done")
        await service3.shutdown()

        # 3. Tampering control/tool_policy.json fails closed (fatal_generation=True).
        (gen_root / "control" / "tool_policy.json").write_text(
            json.dumps(
                {
                    "agent_type": "g045",
                    "allow_append": False,
                    "allow_bash": True,
                    "allow_edit": True,
                    "allow_write_overwrite": True,
                    "read_roots": [],
                    "write_roots": [],
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        service4, adapter4 = self.build_service()
        events_tampered = await self._run_turn(service4, b1, first=False)
        self.assertEqual(events_tampered[-1].event_type, "error")
        self.assertEqual(events_tampered[-1].payload["code"], "pi_artifact_identity_mismatch")
        self.assertEqual(events_tampered[-1].terminal_status, "failed")
        # Direct rebuild with missing generation.json + deleted tool_policy also fails closed.
        (gen_root / "generation.json").unlink()
        (gen_root / "control" / "tool_policy.json").unlink()
        with self.assertRaises(ProviderAdapterError) as ctx_rebuild:
            adapter4._rebuild_missing_metadata(gen_root, service4.store.get_generation(str(b1)))
        self.assertTrue(ctx_rebuild.exception.fatal_generation)
        self.assertEqual(ctx_rebuild.exception.code, "pi_tool_policy_missing")

    async def test_pi_cancel_aborts_active_turn(self) -> None:
        service, _ = self.build_service(extra_env={"FAKE_PI_DELAY_SECONDS": "2.0"})
        binding_id = uuid4()
        req_id = uuid4()
        await service.ensure_generation(binding_id, self._pi_spec(self._standard_policy()))

        async def consume():
            out = []
            async for ev in service.stream_turn(
                binding_id,
                TurnRequest(
                    request_id=req_id,
                    user_message="slow",
                    requested_model_id="gpt-5.6-sol",
                    requested_thinking_level="medium",
                    requested_provider_model_slug="openai-codex/gpt-5.6-sol",
                    bootstrap_context={"continuity_anchor": "slow"},
                    runtime_mcp_tools=STANDARD_MCP_MANIFEST,
                ),
            ):
                out.append(ev)
            return out

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.4)
        cancel_res = await service.cancel(binding_id, req_id)
        events = await task
        self.assertEqual(cancel_res.status, "cancelled")
        self.assertEqual(events[-1].terminal_status, "cancelled")

    async def test_f01_certified_done_and_error_survive_mailbox_cleanup_oserror_and_recover(self) -> None:
        """Stage 2 R1 F-01: post-certification cleanup OSError must never rewrite terminal truth."""
        service, adapter = self.build_service()
        binding_id = uuid4()
        await service.ensure_generation(binding_id, self._pi_spec(self._standard_policy()))

        # 1. Valid consumed receipt + provider done + forced cleanup OSError -> done/completed preserved!
        real_cleanup = EphemeralMailbox.cleanup_request
        cleanup_calls = 0

        def _failing_cleanup(mb_self):
            nonlocal cleanup_calls
            cleanup_calls += 1
            raise OSError("simulated windows lock on mailbox")

        with patch.object(EphemeralMailbox, "cleanup_request", _failing_cleanup):
            events_done = await self._run_turn(service, binding_id, first=True)

        self.assertEqual(events_done[-1].event_type, "done")
        self.assertEqual(events_done[-1].payload, {"finish_reason": "stop"})
        self.assertEqual(events_done[-1].terminal_status, "completed")
        self.assertGreaterEqual(cleanup_calls, 1)
        self.assertIn(str(binding_id), adapter._mailbox_cleanup_residue)

        # Simulate leftover pending.json residue from the failed cleanup, then verify next turn
        # retries cleanup cleanly and is NOT permanently blocked by ephemeral_pending_conflict.
        mailbox_root = self._gen_root(binding_id) / "mailbox"
        (mailbox_root / "pending.json").write_text('{"stale":true}', encoding="utf-8")
        events_next = await self._run_turn(service, binding_id, first=False)
        self.assertEqual(events_next[-1].event_type, "done")
        self.assertNotIn(str(binding_id), adapter._mailbox_cleanup_residue)
        self.assertFalse((mailbox_root / "pending.json").exists())

        # 2. Valid consumed receipt + provider error (stopReason=error) + cleanup OSError -> preserves pi_result_error!
        await service.shutdown()
        service_err, _ = self.build_service(extra_env={"FAKE_PI_STOP_REASON": "error"})
        b_err = uuid4()
        await service_err.ensure_generation(b_err, self._pi_spec(self._standard_policy()))
        with patch.object(EphemeralMailbox, "cleanup_request", _failing_cleanup):
            events_err = await self._run_turn(service_err, b_err, first=True)
        self.assertEqual(events_err[-1].event_type, "error")
        self.assertEqual(events_err[-1].payload["code"], "pi_result_error")
        self.assertEqual(events_err[-1].terminal_status, "failed")
        await service_err.shutdown()

        # 3. Missing/invalid receipt STILL fails closed (ephemeral_receipt_missing, indeterminate).
        service_bad, _ = self.build_service(extra_env={"FAKE_PI_SKIP_MAILBOX": "1"})
        b_bad = uuid4()
        await service_bad.ensure_generation(b_bad, self._pi_spec(self._standard_policy()))
        events_bad = await self._run_turn(service_bad, b_bad, first=True)
        self.assertEqual(events_bad[-1].event_type, "error")
        self.assertEqual(events_bad[-1].payload["code"], "ephemeral_receipt_missing")
        self.assertEqual(events_bad[-1].terminal_status, "indeterminate")
        # Ensure real_cleanup reference stays unused-warning free.
        self.assertTrue(callable(real_cleanup))

    async def test_f02_active_turn_ro_roots_never_leaks_prior_inspection_across_turns_or_restart(self) -> None:
        """Stage 2 R1 F-02: prepare_turn replaces roots from empty base; startup clears stale roots."""
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node executable required for F-02 gate verification")

        service1, adapter1 = self.build_service()
        binding_id = uuid4()
        await service1.ensure_generation(binding_id, self._pi_spec(self._standard_policy()))
        gen_root = self._gen_root(binding_id)

        # Turn A: complete turn 1, then simulate a prior turn's staged inspection still present on disk
        # (including stale active_turn_ro_roots.json as if unlink had failed on Windows).
        req_a = uuid4()
        self.assertEqual((await self._run_turn(service1, binding_id, first=True, request_id=req_a))[-1].event_type, "done")
        staged_insp = await adapter1.stage_inspection(
            str(binding_id),
            str(req_a),
            "item-1",
            "image/png",
            VALID_PNG,
            guard=lambda: None,
        )
        self.assertTrue(staged_insp.is_file())
        pre_turn_b_roots = json.loads((gen_root / "active_turn_ro_roots.json").read_text(encoding="utf-8"))
        self.assertEqual(pre_turn_b_roots.get("turn_inspections"), str(staged_insp.parent))

        # Turn B: attachment ONLY (no inspection). Must replace snapshot from empty base!
        req_b = uuid4()
        txt_bytes = b"turn-b-note"
        await service1.stage_attachment(binding_id, req_b, "att-2", txt_bytes)
        att_manifest = AttachmentManifest(
            artifact_id="att-2",
            display_name="b.txt",
            mime_type="text/plain",
            size=len(txt_bytes),
            sha256=hashlib.sha256(txt_bytes).hexdigest(),
        )
        ev_b = await self._run_turn(
            service1,
            binding_id,
            first=False,
            attachments=(att_manifest,),
            request_id=req_b,
        )
        self.assertEqual(ev_b[-1].event_type, "done")

        # Inspect the exact active_turn_ro_roots.json captured DURING turn B execution.
        turn_snapshots = [
            json.loads(line)["turn_active_roots"]
            for line in self.record_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and "turn_active_roots" in json.loads(line)
        ]
        turn_b_roots = turn_snapshots[-1]
        self.assertIsNotNone(turn_b_roots)
        self.assertEqual(turn_b_roots.get("request_id"), str(req_b))
        self.assertIn("turn_attachments", turn_b_roots)
        self.assertNotIn("turn_inspections", turn_b_roots)

        # Verify production Node gate blocks reading turn A's inspection under turn B's snapshot
        # AND omits unconfigured turn_inspections/ from the allowed aliases hint!
        gate_ts = EXOCORE_PI_EXTENSION_PATH.with_name("exocore_policy_gate.ts")
        probe_script = self.root / "f02_gate_check.mjs"
        probe_script.write_text(
            f"""
import assert from "node:assert/strict";
import {{ pathToFileURL }} from "node:url";
const mod = await import(pathToFileURL({json.dumps(str(gate_ts))}).href);
const policy = {json.dumps(self._standard_policy().model_dump(mode="json"))};
const turnBRoots = {json.dumps(turn_b_roots)};
const resOld = mod.evaluateStandardToolCall("read", {{ path: "turn_inspections/item-1.png" }}, policy, turnBRoots);
assert.equal(resOld.block, true, "Stale turn A inspection must be blocked in turn B");
const allowedPart = resOld.reason.split("Allowed aliases:")[1] || "";
assert.ok(allowedPart.includes("turn_attachments/"), `Expected active turn_attachments/ in allowed list: ${{resOld.reason}}`);
assert.ok(!allowedPart.includes("turn_inspections/"), `Unconfigured turn_inspections/ should not be listed as allowed: ${{resOld.reason}}`);
const resAtt = mod.evaluateStandardToolCall("read", {{ path: "turn_attachments/att-2.txt" }}, policy, turnBRoots);
assert.equal(resAtt.block, false, "Current turn B attachment must be readable");
console.log("F02_GATE_OK");
""",
            encoding="utf-8",
        )
        proc = subprocess.run(
            [node_bin, str(probe_script)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("F02_GATE_OK", proc.stdout)

        # Same-turn stage_inspection AFTER prepare preserves same-request turn_attachments and adds turn_inspections!
        req_c = uuid4()
        adapter1._replace_active_turn_ro_roots(
            gen_root,
            request_id=str(req_c),
            turn_attachments=str((gen_root / "workspace" / str(req_b) / "attachments").resolve()),
        )
        staged_c = await adapter1.stage_inspection(
            str(binding_id),
            str(req_c),
            "item-7",
            "image/png",
            VALID_PNG,
            guard=lambda: None,
        )
        same_turn_roots = json.loads((gen_root / "active_turn_ro_roots.json").read_text(encoding="utf-8"))
        self.assertEqual(same_turn_roots["request_id"], str(req_c))
        self.assertIn("turn_attachments", same_turn_roots)
        self.assertEqual(same_turn_roots["turn_inspections"], str(staged_c.parent))

        # Crash/restart recovery: stale active_turn_ro_roots.json on disk is cleared at startup!
        await service1.shutdown()
        self.assertTrue((gen_root / "active_turn_ro_roots.json").is_file())
        _service2, _adapter2 = self.build_service()
        self.assertFalse((gen_root / "active_turn_ro_roots.json").exists())


class PiExtensionPolicyGateNodeTests(unittest.TestCase):
    """Execute real `exocore_policy_gate.ts` under Node v24 against real filesystem/junctions."""

    def test_standard_path_gate_aliases_no_overwrite_append_junction_and_mailbox(self) -> None:
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node executable not available")

        gate_ts = EXOCORE_PI_EXTENSION_PATH.with_name("exocore_policy_gate.ts")
        with tempfile.TemporaryDirectory(prefix="pi-gate-test-") as tmpdir:
            root = Path(tmpdir).resolve()
            personal = root / "Agent_3"
            agora = root / "Agora"
            outside = root / "HostSecretVault"
            turn_att = root / "gen_private" / "workspace" / "req1" / "attachments"
            turn_insp = root / "gen_private" / "workspace" / "req1" / "inspections"
            for d in (personal, agora, outside, turn_att, turn_insp, agora / "sub"):
                d.mkdir(parents=True, exist_ok=True)
            (personal / "note.md").write_text("personal-note", encoding="utf-8")
            (agora / "existing.md").write_text("original-body", encoding="utf-8")
            (agora / "sub" / "a.txt").write_text("sub-body", encoding="utf-8")
            (outside / "secret.txt").write_text("top-secret", encoding="utf-8")
            (turn_att / "att-1.txt").write_text("attached", encoding="utf-8")
            (turn_insp / "item-9.png").write_bytes(VALID_PNG)

            # Create a real Windows NTFS junction (or POSIX symlink) inside agora -> HostSecretVault.
            escape_link = agora / "escape_link"
            if os.name == "nt":
                res = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(escape_link), str(outside)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
            else:
                escape_link.symlink_to(outside, target_is_directory=True)

            # Prepare a real EphemeralMailbox for Node consumption test.
            mailbox_root = root / "mailbox"
            mb = EphemeralMailbox(
                mailbox_root,
                binding_id="b-1",
                generation_id="g-1",
                ttl_seconds=60,
            )
            payload_hash = mb.prepare("req-1", "hot-ephemeral-canary")

            test_script = root / "run_gate_checks.mjs"
            test_script.write_text(
                f"""
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import {{ pathToFileURL }} from "node:url";

const mod = await import(pathToFileURL({json.dumps(str(gate_ts))}).href);

const policy = {{
  agent_type: "standard",
  read_roots: [
    {{ alias: "personal", root: {json.dumps(str(personal))} }},
    {{ alias: "agora", root: {json.dumps(str(agora))} }},
  ],
  write_roots: [
    {{ alias: "agora", root: {json.dumps(str(agora))} }},
  ],
  allow_bash: false,
  allow_edit: false,
  allow_write_overwrite: false,
  allow_append: true,
}};
const activeRoots = {{
  turn_attachments: {json.dumps(str(turn_att))},
  turn_inspections: {json.dumps(str(turn_insp))},
}};
const forbiddenLeaks = [{json.dumps(str(root))}, {json.dumps(str(outside))}, "HostSecretVault"];
const assertNoLeak = (reason) => {{
  for (const s of forbiddenLeaks) {{
    assert.ok(!reason.includes(s), `Reason leaked host path: ${{reason}}`);
  }}
}};

// 1. Forbidden tools hard-blocked.
for (const tool of ["bash", "powershell", "edit", "unknown_tool", "mcp__other__foo"]) {{
  const res = mod.evaluateStandardToolCall(tool, {{ command: "whoami" }}, policy, activeRoots);
  assert.equal(res.block, true, `${{tool}} must be blocked`);
}}

// 2. Allowed MCP & non-path tools pass.
assert.equal(mod.evaluateStandardToolCall("mcp__exocore_memory__memory_op", {{}}, policy, activeRoots).block, false);
assert.equal(mod.evaluateStandardToolCall("tool_search", {{ query: "skill" }}, policy, activeRoots).block, false);

// 3. Valid logical aliases rewrite cleanly (including Windows backslash & root dir for ls/grep/find).
const rPersonal = mod.evaluateStandardToolCall("read", {{ path: "personal/note.md" }}, policy, activeRoots);
assert.equal(rPersonal.block, false);
assert.equal(path.resolve(rPersonal.rewrittenPath), path.resolve(path.join({json.dumps(str(personal))}, "note.md")));

const rBackslash = mod.evaluateStandardToolCall("read", {{ path: "agora\\\\sub\\\\a.txt" }}, policy, activeRoots);
assert.equal(rBackslash.block, false);
assert.equal(path.resolve(rBackslash.rewrittenPath), path.resolve(path.join({json.dumps(str(agora))}, "sub", "a.txt")));

const rAtt = mod.evaluateStandardToolCall("read", {{ path: "turn_attachments/att-1.txt" }}, policy, activeRoots);
assert.equal(rAtt.block, false);
const rInsp = mod.evaluateStandardToolCall("read", {{ path: "turn_inspections/item-9.png" }}, policy, activeRoots);
assert.equal(rInsp.block, false);

assert.equal(mod.evaluateStandardToolCall("ls", {{ path: "agora" }}, policy, activeRoots).block, false);
assert.equal(mod.evaluateStandardToolCall("find", {{ path: "agora/" }}, policy, activeRoots).block, false);
assert.equal(mod.evaluateStandardToolCall("grep", {{}}, policy, activeRoots).block, true);
assert.equal(mod.evaluateStandardToolCall("ls", {{ path: "" }}, policy, activeRoots).block, true);
assert.equal(mod.evaluateStandardToolCall("read", {{ path: "agora/" }}, policy, activeRoots).block, true);

// 4. Repeated prefix NOT double-stripped and cross-alias NOT crossed.
const rRepeat = mod.evaluateStandardToolCall("read", {{ path: "agora/agora/x.txt" }}, policy, activeRoots);
assert.equal(rRepeat.block, false);
assert.ok(rRepeat.rewrittenPath.endsWith(path.join("Agora", "agora", "x.txt")));

const rCross = mod.evaluateStandardToolCall("read", {{ path: "personal/agora/x.txt" }}, policy, activeRoots);
assert.equal(rCross.block, false);
assert.ok(rCross.rewrittenPath.endsWith(path.join("Agent_3", "agora", "x.txt")));

// 5. Case mismatch, unknown alias, missing project, scope param, absolute path, traversal, ADS all blocked.
const badReads = [
  {{ path: "Agora/existing.md" }},
  {{ path: "PERSONAL/note.md" }},
  {{ path: "project/readme.md" }},
  {{ path: "unknown/file.md" }},
  {{ path: "agora/existing.md", scope: "personal" }},
  {{ path: {json.dumps(str(agora / "existing.md"))} }},
  {{ path: "\\\\\\\\server\\\\share\\\\a.txt" }},
  {{ path: "/etc/passwd" }},
  {{ path: "~/secret" }},
  {{ path: "agora/../HostSecretVault/secret.txt" }},
  {{ path: "agora/file.txt:ads" }},
];
for (const inp of badReads) {{
  const res = mod.evaluateStandardToolCall("read", inp, policy, activeRoots);
  assert.equal(res.block, true, `Expected block for ${{JSON.stringify(inp)}}`);
  assertNoLeak(res.reason);
}}

// 6. Real Windows NTFS junction / symlink escape blocked with zero path leak.
const jRead = mod.evaluateStandardToolCall("read", {{ path: "agora/escape_link/secret.txt" }}, policy, activeRoots);
assert.equal(jRead.block, true, "Junction escape must be blocked");
assertNoLeak(jRead.reason);
const jWrite = mod.evaluateStandardToolCall("write", {{ path: "agora/escape_link/new.txt" }}, policy, activeRoots);
assert.equal(jWrite.block, true, "Junction write escape must be blocked");
assertNoLeak(jWrite.reason);

// 7. Write no-overwrite & agora-only.
assert.equal(mod.evaluateStandardToolCall("write", {{ path: "agora/existing.md" }}, policy, activeRoots).block, true);
assert.equal(fs.readFileSync(path.join({json.dumps(str(agora))}, "existing.md"), "utf8"), "original-body");
assert.equal(mod.evaluateStandardToolCall("write", {{ path: "personal/new.md" }}, policy, activeRoots).block, true);
assert.equal(mod.evaluateStandardToolCall("write", {{ path: "agora/brand_new.md" }}, policy, activeRoots).block, false);

// 8. Append: agora-only, existing parent dir required, appends cleanly without truncating.
assert.equal(mod.evaluateStandardToolCall("append", {{ path: "personal/note.md" }}, policy, activeRoots).block, true);
assert.equal(mod.evaluateStandardToolCall("append", {{ path: "agora/no_such_dir/f.md" }}, policy, activeRoots).block, true);
const appGate = mod.evaluateStandardToolCall("append", {{ path: "agora/existing.md" }}, policy, activeRoots);
assert.equal(appGate.block, false);
mod.executeControlledAppend(appGate.rewrittenPath, appGate.logicalPath, "+appended");
assert.equal(fs.readFileSync(path.join({json.dumps(str(agora))}, "existing.md"), "utf8"), "original-body+appended");

// 9. Scope section contains ONLY logical aliases and ZERO host paths.
const scopeText = mod.buildStandardScopeSection(policy);
assert.ok(scopeText.includes("personal/<relative_path>"));
assert.ok(scopeText.includes("agora/<relative_path>"));
assert.ok(!scopeText.includes("project/<relative_path>"));
assertNoLeak(scopeText);

// 10. Ephemeral mailbox consumption matches Python validate_receipt.
const consumed = mod.consumeEphemeralMailbox({json.dumps(str(mailbox_root))});
assert.equal(consumed, "hot-ephemeral-canary");
console.log("NODE_GATE_SUITE_OK");
""",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [node_bin, str(test_script)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertIn("NODE_GATE_SUITE_OK", proc.stdout)
            # Python EphemeralMailbox validates receipt written by Node!
            mb.validate_receipt("req-1", payload_hash)


class LivePiRpcSmokeTests(unittest.TestCase):
    """Real Pi v1.8.0 RPC smoke: ACTIVE_TOOLS, deferred 3-tool MCP, zero global settings mutation."""

    def test_live_pi_standard_extension_and_zero_settings_pollution(self) -> None:
        launcher = Path.home() / ".pi" / "agent" / "bin" / "pi-launcher.js"
        node_bin = shutil.which("node")
        if not launcher.is_file() or node_bin is None:
            self.skipTest("local Pi v1.8.0 launcher not installed")

        settings_path = Path.home() / ".pi" / "agent" / "settings.json"
        mcp_path = Path.home() / ".pi" / "agent" / "mcp.json"
        settings_before = (
            (settings_path.read_bytes(), settings_path.stat().st_mtime_ns)
            if settings_path.is_file()
            else None
        )
        mcp_before = (
            (mcp_path.read_bytes(), mcp_path.stat().st_mtime_ns)
            if mcp_path.is_file()
            else None
        )

        with tempfile.TemporaryDirectory(prefix="pi-live-smoke-") as tmpdir:
            root = Path(tmpdir).resolve()
            personal = root / "Agent_3"
            agora = root / "Agora"
            sessions = root / "sessions"
            workspace = root / "workspace"
            for d in (personal, agora, sessions, workspace):
                d.mkdir(parents=True)

            # Minimal 3-tool dummy MCP stdio server mirroring standard ExoCore Memory MCP.
            dummy_mcp = root / "dummy_std_mcp.py"
            dummy_mcp.write_text(
                """
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    method = req.get("method")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "exocore-memory", "version": "0.1"}}}
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"tools": [
            {"name": "memory_op", "description": "std memory op", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "memory_search", "description": "std memory search", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "use_skill", "description": "std use skill", "inputSchema": {"type": "object", "properties": {}}},
        ]}}
    elif rid is not None:
        resp = {"jsonrpc": "2.0", "id": rid, "result": {}}
    else:
        continue
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""",
                encoding="utf-8",
            )

            # Inspection helper extension that prints active/all tools on `/inspect_tools`.
            inspect_ext = root / "inspect_ext.ts"
            inspect_ext.write_text(
                """
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
export default function (pi: ExtensionAPI) {
  pi.registerCommand("inspect_tools", {
    description: "Record active and all tools into session entry",
    handler: async () => {
      const allTools = pi.getAllTools().map((t) => ({ name: t.name, exposure: (t as any).exposure }));
      const activeTools = pi.getActiveTools();
      pi.appendEntry("tool_audit", { allTools, activeTools });
    },
  });
}
""",
                encoding="utf-8",
            )

            permissions_path = root / "permissions.json"
            permissions_path.write_text(
                json.dumps(
                    {
                        "agent_type": "standard",
                        "read_roots": [
                            {"alias": "personal", "root": str(personal)},
                            {"alias": "agora", "root": str(agora)},
                        ],
                        "write_roots": [{"alias": "agora", "root": str(agora)}],
                        "allow_bash": False,
                        "allow_edit": False,
                        "allow_write_overwrite": False,
                        "allow_append": True,
                    }
                ),
                encoding="utf-8",
            )
            mcp_cfg_path = root / "mcp_config.json"
            mcp_cfg_path.write_text(
                json.dumps(
                    {
                        "servers": [
                            {
                                "name": "exocore-memory",
                                "source": "exocore-runtime",
                                "scope": "extension",
                                "config": {
                                    "type": "stdio",
                                    "command": sys.executable,
                                    "args": [str(dummy_mcp)],
                                    "enabled": True,
                                    "exposure": "deferred",
                                    "toolExposure": {
                                        "memory_op": "direct",
                                        "memory_search": "direct",
                                    },
                                    "timeout": 15,
                                    "description": "ExoCore standard memory MCP",
                                },
                            }
                        ],
                        "autoEnableCodemode": False,
                        "errors": [],
                    }
                ),
                encoding="utf-8",
            )
            sys_prompt = root / "system_prompt.md"
            sys_prompt.write_text("Standard Pi smoke system prompt.\n", encoding="utf-8")

            env = os.environ.copy()
            env["EXOCORE_PI_PERMISSIONS_PATH"] = str(permissions_path)
            env["EXOCORE_PI_MCP_CONFIG_PATH"] = str(mcp_cfg_path)
            env["EXOCORE_PI_MCP_LOG_PATH"] = str(root / "mcp.log")
            env["EXOCORE_PI_MCP_STARTUP_WAIT_MS"] = "15000"

            cmd = [
                node_bin,
                str(launcher),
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
                "openai-codex",
                "--model",
                "gpt-5.6-sol",
                "--thinking",
                "medium",
                "--models",
                "openai-codex/gpt-5.6-sol",
                "--tools",
                "read,grep,find,ls,write,append,tool_search,mcp__exocore_memory__*",
                "--system-prompt",
                str(sys_prompt),
                "--session-dir",
                str(sessions),
                "--session-id",
                "smoke-std-001",
                "-e",
                "builtin:tool-search",
                "-e",
                str(EXOCORE_PI_EXTENSION_PATH),
                "-e",
                str(inspect_ext),
            ]
            import threading
            import time

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(workspace),
                env=env,
            )
            responses: dict[str, dict] = {}
            stderr_lines: list[str] = []

            def _read_out() -> None:
                assert proc.stdout is not None
                for raw in proc.stdout:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("type") == "response" and "id" in rec:
                        responses[rec["id"]] = rec

            def _read_err() -> None:
                assert proc.stderr is not None
                for raw in proc.stderr:
                    stderr_lines.append(raw.decode("utf-8", errors="replace").rstrip())

            t_out = threading.Thread(target=_read_out, daemon=True)
            t_err = threading.Thread(target=_read_err, daemon=True)
            t_out.start()
            t_err.start()

            def _send(req_id: str, payload: dict, timeout: float = 20.0) -> dict:
                assert proc.stdin is not None
                proc.stdin.write((json.dumps({"id": req_id, **payload}) + "\n").encode("utf-8"))
                proc.stdin.flush()
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if req_id in responses:
                        return responses[req_id]
                    time.sleep(0.05)
                raise TimeoutError(f"Timeout waiting for {req_id}; stderr={stderr_lines}")

            try:
                r1 = _send("c1", {"type": "get_state"})
                self.assertTrue(r1["success"])
                # Poll /inspect_tools until the stdio MCP child finishes connecting (<= 10s).
                audit = None
                deadline = time.monotonic() + 10.0
                attempt = 0
                while time.monotonic() < deadline:
                    attempt += 1
                    _send(f"p{attempt}", {"type": "prompt", "message": "/inspect_tools"})
                    r_ent = _send(f"e{attempt}", {"type": "get_entries"})
                    self.assertTrue(r_ent["success"])
                    entries = r_ent["data"]["entries"]
                    audits = [e["data"] for e in entries if e.get("customType") == "tool_audit"]
                    if audits and "mcp__exocore_memory__memory_op" in audits[-1]["activeTools"]:
                        audit = audits[-1]
                        break
                    time.sleep(0.25)
                if audit is None and audits:
                    audit = audits[-1]
                assert proc.stdin is not None
                proc.stdin.close()
                proc.wait(timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                t_out.join(timeout=2)
                t_err.join(timeout=2)

            self.assertEqual(proc.returncode, 0, "\n".join(stderr_lines))
            self.assertIsNotNone(audit)
            active = set(audit["activeTools"])
            all_by_name = {t["name"]: t.get("exposure") for t in audit["allTools"]}

            # Standard ACTIVE_TOOLS strictly excludes bash and edit!
            self.assertNotIn("bash", active)
            self.assertNotIn("edit", active)
            for expected_active in (
                "read",
                "grep",
                "find",
                "ls",
                "write",
                "append",
                "tool_search",
                "mcp__exocore_memory__memory_op",
                "mcp__exocore_memory__memory_search",
            ):
                self.assertIn(expected_active, active)
            # Deferred standard tool is registered as deferred, NOT active; no g045 tools exist.
            self.assertEqual(all_by_name.get("mcp__exocore_memory__use_skill"), "deferred")
            self.assertNotIn("mcp__exocore_memory__use_skill", active)
            self.assertNotIn("mcp__exocore_memory__private_log", all_by_name)
            self.assertNotIn("mcp__exocore_memory__register", all_by_name)

        # Verify ZERO mutation to ~/.pi/agent/settings.json and ~/.pi/agent/mcp.json!
        if settings_before is not None:
            self.assertEqual(
                (settings_path.read_bytes(), settings_path.stat().st_mtime_ns),
                settings_before,
            )
        if mcp_before is not None:
            self.assertEqual(
                (mcp_path.read_bytes(), mcp_path.stat().st_mtime_ns),
                mcp_before,
            )


if __name__ == "__main__":
    unittest.main()
