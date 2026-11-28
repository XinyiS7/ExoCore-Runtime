import contextlib
import os
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from uuid import uuid4

from exocore_runtime.contracts import (
    GenerationSpec,
    TurnRequest,
    runtime_mcp_manifest_sha256,
)
from exocore_runtime.errors import ProviderAdapterError
from exocore_runtime.providers.antigravity.adapter import AntigravityAdapter
from exocore_runtime.providers.antigravity.diagnostics import FailureDiagnostics
from exocore_runtime.providers.antigravity.process import AgyProcessConfig, AgyProcessSupervisor
from exocore_runtime.service import RuntimeService
from exocore_runtime.state_store import RuntimeStateStore


_PROCESS_LOGGER = "exocore_runtime.providers.antigravity.process"


async def collect(service, binding_id, request):
    return [event async for event in service.stream_turn(binding_id, request)]


class V2AntigravityRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.state_path = self.root / "runtime.sqlite3"
        self.data_root = self.root / "providers"
        self.evidence_path = self.root / "evidence.jsonl"
        memory_server_marker = (
            self.root / "engines" / "mcp" / "servers" / "memory" / "server.py"
        )
        memory_server_marker.parent.mkdir(parents=True)
        memory_server_marker.write_text("# test Memory MCP marker\n", encoding="utf-8")
        self.binding_id = uuid4()
        self.spec = GenerationSpec(
            runtime_kind="antigravity",
            bootstrap_fingerprint="bootstrap",
            system_instructions="private system canary",
        )
        self.services = []

    async def asyncTearDown(self) -> None:
        for service in reversed(self.services):
            try:
                await service.shutdown()
            except ProviderAdapterError:
                pass
        self.temp.cleanup()

    def build_service(self, scenario="normal", **config_overrides):
        fixture = Path(__file__).resolve().parents[1] / "fixtures" / "fake_agy.py"
        config = AgyProcessConfig(
            command_prefix=(sys.executable, str(fixture)),
            init_timeout_seconds=0.5,
            idle_timeout_seconds=0.5,
            hard_timeout_seconds=3,
            close_timeout_seconds=0.5,
            result_settle_seconds=config_overrides.pop("result_settle_seconds", 0.02),
            require_official_executable=False,
            **config_overrides,
            environment_overrides={
                "FAKE_AGY_SCENARIO": scenario,
                "FAKE_AGY_RELEASE": str(self.root / "release"),
                "FAKE_AGY_EVIDENCE": str(self.evidence_path),
                "FAKE_AGY_CONVERSATION": "11111111-2222-3333-4444-555555555555",
                "FAKE_AGY_WITHDRAWN_MARKER": str(self.root / "withdrawn-marker"),
                "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            },
        )
        adapter = AntigravityAdapter(
            self.data_root,
            AgyProcessSupervisor(config),
            memory_mcp_root=self.root,
            mailbox_ttl_seconds=30,
        )
        service = RuntimeService(RuntimeStateStore(self.state_path), {"antigravity": adapter})
        self.services.append(service)
        return service, adapter

    def turn(
        self,
        *,
        thinking="auto",
        model="gemini-3.1-pro-preview",
        provider_model_slug=None,
        bootstrap=None,
        request_id=None,
    ):
        return TurnRequest(
            request_id=request_id or uuid4(),
            user_message="CURRENT-USER-CANARY",
            requested_model_id=model,
            requested_thinking_level=thinking,
            requested_provider_model_slug=provider_model_slug,
            runtime_mcp_tools=({"name": "memory_search", "eager": True, "max_call_seconds": None},),
            bootstrap_context=bootstrap,
            ephemeral_current="EPHEMERAL-CANARY",
        )

    def evidence(self):
        if not self.evidence_path.exists():
            return []
        return [json.loads(line) for line in self.evidence_path.read_text(encoding="utf-8").splitlines()]

    async def test_medium_thinking_runs_at_the_medium_tier(self) -> None:
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        events = await collect(
            service, self.binding_id, self.turn(thinking="medium", bootstrap={"history": []})
        )
        self.assertEqual(events[-1].event_type, "done")
        resolved = next(event for event in events if event.event_type == "execution_resolved")
        self.assertEqual(resolved.payload["effective_provider_model_slug"], "gemini-3.1-pro-medium")
        self.assertEqual(resolved.payload["effective_effort"], "medium")
        argv = next(item for item in self.evidence() if item["kind"] == "spawn")["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-3.1-pro-medium")
        # The tier travels in the slug alone; AGY rejects ``--effort`` for some
        # tiers (``gemini-4-argon-low``), so no effort flag is ever sent.
        self.assertNotIn("--effort", argv)

    async def test_requested_provider_slug_survives_restart_and_runs_verbatim(self) -> None:
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        turn = self.turn(
            thinking="high",
            model="gemini-4-hydrogen",
            provider_model_slug="gemini-4-hydrogen-xhigh",
            bootstrap={"history": []},
        )
        service.store.claim_request(
            str(self.binding_id),
            str(turn.request_id),
            service._request_hash(turn),
            turn.requested_model_id,
            turn.requested_thinking_level,
            "dead-owner",
            requested_provider_model_slug=turn.requested_provider_model_slug,
        )

        restarted, _ = self.build_service()
        events = await collect(restarted, self.binding_id, turn)

        resolved = next(
            event for event in events if event.event_type == "execution_resolved"
        )
        self.assertEqual(
            resolved.payload["effective_provider_model_slug"],
            "gemini-4-hydrogen-xhigh",
        )
        self.assertEqual(resolved.payload["effective_effort"], "xhigh")
        self.assertEqual(
            resolved.payload["resolver_policy_revision"],
            "agy-gemini-tier-v4",
        )
        argv = next(item for item in self.evidence() if item["kind"] == "spawn")["argv"]
        self.assertEqual(
            argv[argv.index("--model") + 1],
            "gemini-4-hydrogen-xhigh",
        )
        self.assertNotIn("--effort", argv)

    async def test_slug_missing_from_agy_models_fails_closed_before_spawn(self) -> None:
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        events = await collect(
            service,
            self.binding_id,
            self.turn(model="gemini-3.7-flash", bootstrap={"history": []}),
        )
        self.assertEqual(events[-1].payload, {"code": "frozen_execution_unavailable"})
        self.assertFalse(any(item["kind"] == "spawn" for item in self.evidence()))

    async def test_missing_tier_fails_closed_without_downgrading(self) -> None:
        # ``gemini-3.6-flash`` is listed at its high tier only, so asking for a
        # level that resolves to another tier must fail instead of quietly
        # falling back to the tier that happens to exist.
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        events = await collect(
            service,
            self.binding_id,
            self.turn(
                model="gemini-3.6-flash",
                thinking="low",
                bootstrap={"history": []},
            ),
        )
        self.assertEqual(events[-1].payload, {"code": "frozen_execution_unavailable"})
        self.assertFalse(any(item["kind"] == "spawn" for item in self.evidence()))

    async def test_unsupported_resolution_is_durable_and_precedes_any_spawn(self) -> None:
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        unsupported = self.turn(model="claude-sonnet-4-6", bootstrap={"history": []})
        events = await collect(service, self.binding_id, unsupported)
        self.assertEqual(events[-1].payload, {"code": "unsupported_requested_execution"})
        record = service.store.get_request(str(self.binding_id), str(unsupported.request_id))
        self.assertEqual(record.resolution_status, "unsupported")
        self.assertIsNone(record.effective_provider_model_slug)
        self.assertFalse(any(item["kind"] == "spawn" for item in self.evidence()))

    async def test_state_only_put_then_atomic_activation_controls_and_strict_respawn(self) -> None:
        service, _ = self.build_service()
        result = await service.ensure_generation(self.binding_id, self.spec)
        self.assertEqual(result.status, "starting")
        self.assertFalse(any(item["kind"] == "spawn" for item in self.evidence()))

        first = self.turn(bootstrap={"history": []})
        first_events = await collect(service, self.binding_id, first)
        self.assertEqual(
            [event.event_type for event in first_events[:2]],
            ["generation_activated", "execution_resolved"],
        )
        self.assertTrue(
            all("step_type" not in event.payload and "state" not in event.payload for event in first_events[:2])
        )
        generation = service.store.get_generation(str(self.binding_id))
        metadata_path = self.data_root / self.binding_id.hex / "generation.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(metadata["provider_session_id"], generation.provider_session_id)

        # A level change now changes the AGY model+tier pair, so it respawns
        # and resumes the same conversation instead of reusing the process.
        second = self.turn(thinking="high")
        await collect(service, self.binding_id, second)
        spawns = [item for item in self.evidence() if item["kind"] == "spawn"]
        self.assertEqual(len(spawns), 2)
        argv = spawns[-1]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-3.1-pro-high")
        self.assertNotIn("--effort", argv)
        self.assertIn("--conversation", argv)
        self.assertEqual(argv[argv.index("--conversation") + 1], generation.provider_session_id)

        # ``max`` folds onto the same high tier, so the frozen execution is
        # untouched and the running process is reused.
        same_pair = self.turn(thinking="max")
        await collect(service, self.binding_id, same_pair)
        spawns = [item for item in self.evidence() if item["kind"] == "spawn"]
        self.assertEqual(len(spawns), 2)

        same_tier = self.turn(thinking="low")
        await collect(service, self.binding_id, same_tier)
        spawns = [item for item in self.evidence() if item["kind"] == "spawn"]
        self.assertEqual(len(spawns), 3)
        self.assertEqual(
            spawns[-1]["argv"][spawns[-1]["argv"].index("--model") + 1],
            "gemini-3.1-pro-low",
        )

        third = self.turn(model="gemini-3.8-flash")
        await collect(service, self.binding_id, third)
        spawns = [item for item in self.evidence() if item["kind"] == "spawn"]
        self.assertEqual(len(spawns), 4)
        argv = spawns[-1]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-3.8-flash-medium")
        self.assertNotIn("--effort", argv)
        self.assertIn("--conversation", spawns[-1]["argv"])
        index = spawns[-1]["argv"].index("--conversation")
        self.assertEqual(spawns[-1]["argv"][index + 1], generation.provider_session_id)
        self.assertEqual(
            service.store.get_generation(str(self.binding_id)).provider_session_id,
            generation.provider_session_id,
        )

    async def test_artifact_id_sqlite_null_is_adopted_without_fresh_replacement(self) -> None:
        service, adapter = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        turn = self.turn(bootstrap={"history": []})
        payload_hash = service._request_hash(turn)
        service.store.claim_request(
            str(self.binding_id),
            str(turn.request_id),
            payload_hash,
            turn.requested_model_id,
            turn.requested_thinking_level,
            service.instance_id,
        )
        resolution = adapter.resolve_execution(
            turn.requested_model_id, turn.requested_thinking_level
        )
        resolution = resolution.model_copy(
            update={
                "process_options": resolution.process_options.model_copy(
                    update={
                        "mcp_manifest_sha256": runtime_mcp_manifest_sha256(
                            turn.runtime_mcp_tools
                        )
                    }
                )
            }
        )
        service.store.freeze_resolution(
            str(self.binding_id), str(turn.request_id), service.instance_id, resolution
        )
        acquired = await adapter.prepare_turn(
            service.store.get_generation(str(self.binding_id)),
            turn,
            resolution.process_options,
            is_first_turn=True,
        )
        self.assertIsNone(service.store.get_generation(str(self.binding_id)).provider_session_id)
        await adapter.shutdown()

        restarted, _ = self.build_service()
        events = await collect(restarted, self.binding_id, turn)
        self.assertEqual(events[0].event_type, "generation_activated")
        self.assertEqual(events[0].payload["provider_session_id"], acquired.provider_session_id)
        self.assertEqual(
            restarted.store.get_generation(str(self.binding_id)).provider_session_id,
            acquired.provider_session_id,
        )
        spawns = [item for item in self.evidence() if item["kind"] == "spawn"]
        self.assertIn("--conversation", spawns[-1]["argv"])

    async def test_sqlite_id_restores_missing_artifact_session_and_conflict_fails_before_stdin(self) -> None:
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        await collect(service, self.binding_id, self.turn(bootstrap={"history": []}))
        session_id = service.store.get_generation(str(self.binding_id)).provider_session_id
        await service.shutdown()
        metadata_path = self.data_root / self.binding_id.hex / "generation.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["provider_session_id"] = None
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        restarted, _ = self.build_service()
        restored_turn = self.turn(thinking="low")
        restored = await collect(restarted, self.binding_id, restored_turn)
        self.assertEqual(restored[-1].terminal_status, "completed")
        restored_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(restored_metadata["provider_session_id"], session_id)
        await restarted.shutdown()

        conflict = json.loads(metadata_path.read_text(encoding="utf-8"))
        conflict["provider_session_id"] = "different-session"
        metadata_path.write_text(json.dumps(conflict), encoding="utf-8")
        conflicted, _ = self.build_service()
        before_turns = len([item for item in self.evidence() if item["kind"] == "turn"])
        events = await collect(conflicted, self.binding_id, self.turn())
        self.assertEqual(events[-1].payload, {"code": "agy_artifact_session_conflict"})
        after_turns = len([item for item in self.evidence() if item["kind"] == "turn"])
        self.assertEqual(after_turns, before_turns)

    async def test_both_session_sources_empty_allow_a_new_request_to_retry_fresh(self) -> None:
        failing, failing_adapter = self.build_service("init_timeout")
        await failing.ensure_generation(self.binding_id, self.spec)
        failed = await collect(failing, self.binding_id, self.turn(bootstrap={"history": []}))
        self.assertEqual(failed[-1].payload, {"code": "agy_init_timeout"})
        generation = failing.store.get_generation(str(self.binding_id))
        self.assertEqual((generation.status, generation.provider_session_id), ("starting", None))
        metadata_path = self.data_root / self.binding_id.hex / "generation.json"
        self.assertIsNone(json.loads(metadata_path.read_text(encoding="utf-8"))["provider_session_id"])
        await failing_adapter.shutdown()

        retried, _ = self.build_service()
        events = await collect(retried, self.binding_id, self.turn(bootstrap={"history": []}))
        self.assertEqual(events[0].event_type, "generation_activated")
        self.assertEqual(events[-1].terminal_status, "completed")
        self.assertIsNotNone(retried.store.get_generation(str(self.binding_id)).provider_session_id)

    async def test_known_sqlite_session_rebuilds_fully_missing_metadata(self) -> None:
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        await collect(service, self.binding_id, self.turn(bootstrap={"history": []}))
        session_id = service.store.get_generation(str(self.binding_id)).provider_session_id
        await service.shutdown()
        metadata_path = self.data_root / self.binding_id.hex / "generation.json"
        metadata_path.unlink()

        restarted, _ = self.build_service()
        events = await collect(restarted, self.binding_id, self.turn(thinking="low"))
        self.assertEqual(events[-1].terminal_status, "completed")
        rebuilt = json.loads(metadata_path.read_text(encoding="utf-8"))
        self.assertEqual(rebuilt["provider_session_id"], session_id)
        spawn = [item for item in self.evidence() if item["kind"] == "spawn"][-1]
        index = spawn["argv"].index("--conversation")
        self.assertEqual(spawn["argv"][index + 1], session_id)

    async def test_known_resume_mismatch_is_stable_and_never_fresh(self) -> None:
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        await collect(service, self.binding_id, self.turn(bootstrap={"history": []}))
        session_id = service.store.get_generation(str(self.binding_id)).provider_session_id
        await service.shutdown()

        mismatched, _ = self.build_service("resume_mismatch")
        events = await collect(mismatched, self.binding_id, self.turn(thinking="low"))
        self.assertEqual(events[-1].payload, {"code": "resume_identity_mismatch"})
        self.assertEqual(
            mismatched.store.get_generation(str(self.binding_id)).provider_session_id,
            session_id,
        )
        spawn = [item for item in self.evidence() if item["kind"] == "spawn"][-1]
        self.assertIn("--conversation", spawn["argv"])
        index = spawn["argv"].index("--conversation")
        self.assertEqual(spawn["argv"][index + 1], session_id)


    async def test_init_stderr_after_server_withdrawal_reports_frozen_execution_unavailable(self) -> None:
        service, adapter = self.build_service("model_withdrawn")
        await service.ensure_generation(self.binding_id, self.spec)
        with self.assertLogs(_PROCESS_LOGGER, level="WARNING") as logs:
            events = await collect(
                service, self.binding_id, self.turn(bootstrap={"history": []})
            )
        self.assertEqual(events[-1].payload, {"code": "frozen_execution_unavailable"})
        self.assertNotIn("gemini-3.1-pro-high", adapter.supervisor.available_model_slugs)
        self.assertEqual(len([item for item in self.evidence() if item["kind"] == "models"]), 2)
        self.assertTrue(any("invalid model selection" in line for line in logs.output))
        self.assertFalse(
            any("invalid model selection" in json.dumps(event.payload) for event in events)
        )

    async def test_init_stderr_with_listed_model_keeps_original_code(self) -> None:
        service, adapter = self.build_service("init_stderr_model_listed")
        await service.ensure_generation(self.binding_id, self.spec)
        events = await collect(service, self.binding_id, self.turn(bootstrap={"history": []}))
        self.assertEqual(events[-1].payload, {"code": "agy_init_stderr"})
        self.assertIn("gemini-3.1-pro-high", adapter.supervisor.available_model_slugs)
        self.assertEqual(len([item for item in self.evidence() if item["kind"] == "models"]), 2)

    async def test_failed_model_refresh_keeps_original_init_code(self) -> None:
        service, adapter = self.build_service("model_withdrawn_refresh_fails")
        await service.ensure_generation(self.binding_id, self.spec)
        events = await collect(service, self.binding_id, self.turn(bootstrap={"history": []}))
        self.assertEqual(events[-1].payload, {"code": "agy_init_stderr"})
        self.assertIn("gemini-3.1-pro-high", adapter.supervisor.available_model_slugs)

    async def test_resume_after_server_withdrawal_is_not_rewritten(self) -> None:
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        await collect(service, self.binding_id, self.turn(bootstrap={"history": []}))
        await service.shutdown()

        withdrawn, _ = self.build_service("model_withdrawn")
        events = await collect(withdrawn, self.binding_id, self.turn(thinking="low"))
        self.assertEqual(events[-1].payload, {"code": "frozen_execution_unavailable"})
        spawn = [item for item in self.evidence() if item["kind"] == "spawn"][-1]
        self.assertIn("--conversation", spawn["argv"])

    async def test_resume_init_stderr_with_listed_model_stays_wrapped(self) -> None:
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        await collect(service, self.binding_id, self.turn(bootstrap={"history": []}))
        await service.shutdown()

        failing, _ = self.build_service("init_stderr_model_listed")
        events = await collect(failing, self.binding_id, self.turn(thinking="low"))
        self.assertEqual(events[-1].payload, {"code": "provider_session_unavailable"})


    async def failure_evidence(self, scenario, code):
        service, _ = self.build_service(scenario)
        await service.ensure_generation(self.binding_id, self.spec)
        request = self.turn(bootstrap={"history": []})
        events = await collect(service, self.binding_id, request)
        self.assertEqual(events[-1].payload, {"code": code})
        path = self.root / "diagnostics" / "antigravity" / str(self.binding_id) / f"{request.request_id}.json"
        evidence = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(evidence["binding_id"], str(self.binding_id))
        self.assertEqual(evidence["request_id"], str(request.request_id))
        self.assertEqual(evidence["provider_session_id"], "11111111-2222-3333-4444-555555555555")
        self.assertEqual(evidence["error_code"], code)
        return evidence

    async def test_unmodeled_error_step_is_recorded_and_the_turn_still_finishes(self):
        service, _ = self.build_service("unknown_error_step")
        await service.ensure_generation(self.binding_id, self.spec)
        request = self.turn(bootstrap={"history": []})
        events = await collect(service, self.binding_id, request)
        self.assertEqual(events[-1].event_type, "done")
        evidence = json.loads(
            (self.root / "diagnostics" / "antigravity" / str(self.binding_id)
             / f"{request.request_id}.json").read_text(encoding="utf-8")
        )
        self.assertEqual(evidence["error_code"], "agy_info")
        self.assertEqual(evidence["notes"], [{
            "step_index": 13, "step_type": "error_message", "state": "DONE",
            "error": {"code": "429", "status": "RESOURCE_EXHAUSTED"},
        }])

    def spawn_count(self):
        return sum(item["kind"] == "spawn" for item in self.evidence())

    async def test_synthetic_recovered_answer_error_keeps_process_and_session(self):
        service, _ = self.build_service("answer_error_recovered_synthetic")
        await service.ensure_generation(self.binding_id, self.spec)
        request = self.turn(bootstrap={"history": []})
        events = await collect(service, self.binding_id, request)
        self.assertEqual(
            [event.payload["text"] for event in events if event.event_type == "content_delta"],
            ["partial-answer", "fixture-answer"],
        )
        self.assertEqual(events[-1].event_type, "done")
        self.assertEqual(
            [event for event in events if event.event_type == "lifecycle"
             and event.payload.get("state") == "ERROR"],
            [],
        )
        evidence = json.loads(
            (self.root / "diagnostics" / "antigravity" / str(self.binding_id)
             / f"{request.request_id}.json").read_text(encoding="utf-8")
        )
        self.assertEqual(evidence["error_code"], "agy_info")
        self.assertEqual(
            evidence["notes"],
            [
                {"step_index": 12, "step_type": "agent_response", "state": "ERROR",
                 "error": None, "answer_chars": len("partial-answer")},
                {"step_index": 13, "step_type": "error_message", "state": "DONE",
                 "error": None},
            ],
        )
        spawned = self.spawn_count()
        again = await collect(service, self.binding_id, self.turn())
        self.assertEqual(again[-1].event_type, "done")
        self.assertEqual(self.spawn_count(), spawned)

    async def test_synthetic_exhausted_answer_error_fails_and_keeps_the_process(self):
        evidence = await self.failure_evidence(
            "answer_error_exhausted_synthetic", "agy_result_error"
        )
        self.assertEqual(
            evidence["notes"][0]["answer_chars"], len("partial-answer")
        )
        service = self.services[-1]
        spawned = self.spawn_count()
        again = await collect(service, self.binding_id, self.turn())
        self.assertEqual(again[-1].terminal_status, "failed")
        self.assertEqual(self.spawn_count(), spawned)

    async def test_synthetic_eof_after_answer_error_stays_indeterminate(self):
        service, _ = self.build_service("answer_error_eof_synthetic")
        await service.ensure_generation(self.binding_id, self.spec)
        events = await collect(service, self.binding_id, self.turn(bootstrap={"history": []}))
        self.assertEqual(events[-1].payload, {"code": "agy_unexpected_eof"})
        self.assertEqual(events[-1].terminal_status, "indeterminate")

    async def test_unmodeled_step_carrying_unclassified_text_still_stops(self):
        evidence = await self.failure_evidence("unknown_text_step", "agy_unknown_step")
        step = json.loads(evidence["last_record"]["raw_text"])["step_update"]
        self.assertEqual(step["step_type"], "brand_new_step")

    def diagnostics_file(self, request):
        return json.loads(
            (self.root / "diagnostics" / "antigravity" / str(self.binding_id)
             / f"{request.request_id}.json").read_text(encoding="utf-8")
        )

    async def run_first_turn(self, scenario, **config_overrides):
        service, adapter = self.build_service(scenario, **config_overrides)
        await service.ensure_generation(self.binding_id, self.spec)
        request = self.turn(bootstrap={"history": []})
        events = await collect(service, self.binding_id, request)
        return service, adapter, request, events

    @contextlib.contextmanager
    def release_after_stderr(self, count):
        """Release the fixture once the Runtime has recorded ``count`` stderr lines."""

        original = FailureDiagnostics.record_stderr
        seen = 0

        def recording(diagnostics, line):
            nonlocal seen
            text = original(diagnostics, line)
            seen += 1
            if seen == count:
                (self.root / "release").touch()
            return text

        with mock.patch.object(FailureDiagnostics, "record_stderr", recording):
            yield

    @staticmethod
    def stderr_warnings(logs):
        return [line for line in logs.output if "[agy-stderr]" in line]

    async def test_answer_with_a_result_error_fails_and_keeps_its_text(self):
        # Gate B1 (XinyiS7/ExoCore#80): text, then result ERROR, no error step.
        _, _, request, events = await self.run_first_turn("result_error")
        self.assertEqual(
            [event.payload["text"] for event in events if event.event_type == "content_delta"],
            ["fixture-answer"],
        )
        self.assertEqual(events[-1].payload, {"code": "agy_result_error"})
        self.assertEqual(events[-1].terminal_status, "failed")
        evidence = self.diagnostics_file(request)
        self.assertEqual(evidence["error_code"], "agy_result_error")
        result = json.loads(evidence["result_record"]["raw_text"])["result"]
        self.assertEqual(result["status"], "ERROR")

    async def test_turn_stderr_is_recorded_and_the_turn_completes(self):
        # Gate A1: stderr -> handshake -> text -> SUCCESS.
        with self.release_after_stderr(1), self.assertLogs(_PROCESS_LOGGER, "WARNING") as logs:
            service, _, request, events = await self.run_first_turn("stderr_then_answer")
        self.assertEqual(events[-1].event_type, "done")
        self.assertNotIn("fixture stderr warning", repr([event.payload for event in events]))
        evidence = self.diagnostics_file(request)
        self.assertEqual(evidence["error_code"], "agy_info")
        self.assertEqual(evidence["stderr_lines"], ["fixture stderr warning"])
        self.assertEqual(evidence["stderr_dropped"], 0)
        self.assertEqual(len(self.stderr_warnings(logs)), 1)
        spawned = self.spawn_count()
        again = await collect(service, self.binding_id, self.turn())
        self.assertEqual(again[-1].event_type, "done")
        self.assertEqual(self.spawn_count(), spawned)

    async def test_quota_stderr_before_a_result_error_is_kept_with_the_failure(self):
        # Gate A2: error_message -> quota stderr -> handshake -> result ERROR.
        with self.release_after_stderr(1), self.assertLogs(_PROCESS_LOGGER, "WARNING"):
            _, _, request, events = await self.run_first_turn("quota_stderr_result_error")
        self.assertEqual(events[-1].payload, {"code": "agy_result_error"})
        self.assertEqual(events[-1].terminal_status, "failed")
        evidence = self.diagnostics_file(request)
        self.assertEqual(
            evidence["stderr_lines"], ["Individual quota reached. Resets in 21h14m24s."]
        )
        result = json.loads(evidence["result_record"]["raw_text"])["result"]
        self.assertEqual(result["status"], "ERROR")

    async def test_stderr_then_exit_stays_an_indeterminate_eof(self):
        # Gate A3: stderr -> handshake -> EOF.
        with self.release_after_stderr(1), self.assertLogs(_PROCESS_LOGGER, "WARNING"):
            _, _, request, events = await self.run_first_turn("stderr_then_eof")
        self.assertEqual(events[-1].payload, {"code": "agy_unexpected_eof"})
        self.assertEqual(events[-1].terminal_status, "indeterminate")
        self.assertEqual(
            self.diagnostics_file(request)["stderr_lines"], ["fixture stderr warning"]
        )

    async def test_stderr_inside_the_settle_window_keeps_the_result(self):
        # Gate A4: the fixture is released only once the settle window is open.
        service, adapter = self.build_service("stderr_in_settle", result_settle_seconds=2)
        original_settle = adapter.supervisor._assert_quiet_after_result

        async def settle(session, diagnostics=None):
            (self.root / "release").touch()
            return await original_settle(session, diagnostics)

        adapter.supervisor._assert_quiet_after_result = settle
        await service.ensure_generation(self.binding_id, self.spec)
        request = self.turn(bootstrap={"history": []})
        with self.assertLogs(_PROCESS_LOGGER, "WARNING"):
            events = await collect(service, self.binding_id, request)
        self.assertEqual(events[-1].event_type, "done")
        evidence = self.diagnostics_file(request)
        self.assertEqual(evidence["error_code"], "agy_info")
        self.assertEqual(evidence["stderr_lines"], ["fixture settle stderr"])

    async def test_turn_stderr_is_bounded_and_logged_once(self):
        # Gate A6: 25 stderr lines, then SUCCESS.
        with self.release_after_stderr(25), self.assertLogs(_PROCESS_LOGGER, "WARNING") as logs:
            _, _, request, events = await self.run_first_turn("stderr_flood")
        self.assertEqual(events[-1].event_type, "done")
        evidence = self.diagnostics_file(request)
        self.assertEqual(
            evidence["stderr_lines"], [f"fixture stderr line {index}" for index in range(20)]
        )
        self.assertEqual(evidence["stderr_dropped"], 5)
        self.assertEqual(len(self.stderr_warnings(logs)), 1)

    async def test_large_tool_frame_within_the_default_limit_is_parsed(self):
        # Gate C1: ~200 KiB tool DONE frame, default max_frame_bytes.
        _, _, _, events = await self.run_first_turn("large_tool_frame")
        self.assertEqual(events[-1].event_type, "done")

    async def assert_oversize_frame(self, scenario, channel):
        _, _, request, events = await self.run_first_turn(scenario, max_frame_bytes=4096)
        self.assertEqual(events[-1].payload, {"code": "agy_frame_oversize"})
        self.assertEqual(events[-1].terminal_status, "indeterminate")
        evidence = self.diagnostics_file(request)
        self.assertEqual(evidence["last_record"], {"channel": channel, "oversize": True})
        self.assertEqual(evidence["stderr_lines"], [])

    async def test_oversize_stdout_frame_is_its_own_indeterminate_error(self):
        # Gate C2 (stdout): one line over max_frame_bytes.
        await self.assert_oversize_frame("oversize_stdout", "stdout")

    async def test_oversize_stderr_frame_is_its_own_indeterminate_error(self):
        # Gate C2 (stderr): "diagnostic only" never admits an over-limit line.
        await self.assert_oversize_frame("oversize_stderr", "stderr")

    async def test_oversize_init_frame_ends_the_fresh_generation(self):
        # Gate C3: the init frame itself overruns the limit.
        service, adapter, _, events = await self.run_first_turn("normal", max_frame_bytes=256)
        self.assertEqual(events[-1].payload, {"code": "agy_frame_oversize"})
        self.assertFalse(any(item["kind"] == "turn" for item in self.evidence()))
        self.assertNotIn(str(self.binding_id), adapter.supervisor._sessions)

    async def test_result_error_without_any_answer_still_fails(self):
        evidence = await self.failure_evidence("result_error_no_text", "agy_result_error")
        result = json.loads(evidence["result_record"]["raw_text"])["result"]
        self.assertEqual(result["status"], "ERROR")

    async def test_result_tail_keeps_both_result_and_trigger(self):
        evidence = await self.failure_evidence("event_after_result", "agy_event_after_result")
        self.assertEqual(json.loads(evidence["result_record"]["raw_text"])["result"]["status"], "SUCCESS")
        self.assertEqual(json.loads(evidence["last_record"]["raw_text"])["step_update"]["text_delta"], "late")

    async def test_success_does_not_persist_diagnostics(self):
        service, _ = self.build_service()
        await service.ensure_generation(self.binding_id, self.spec)
        events = await collect(service, self.binding_id, self.turn(bootstrap={"history": []}))
        self.assertEqual(events[-1].event_type, "done")
        self.assertEqual(list(self.root.glob("diagnostics/**/*.json")), [])

if __name__ == "__main__":
    unittest.main()
