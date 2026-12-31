import asyncio
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from pydantic import ValidationError

from exocore_runtime.contracts import (
    GenerationSpec,
    ProcessExecutionOptions,
    RuntimeMcpTool,
    TurnRequest,
)
from exocore_runtime.errors import (
    ConflictError,
    ProviderAdapterError,
    StateResetRequiredError,
)
from exocore_runtime.providers.antigravity.capabilities import (
    LAUNCH_ENVIRONMENT_REVISION,
    SECURITY_POLICY_REVISION,
    resolve_execution,
)
from exocore_runtime.providers.fake import DeterministicFakeAdapter
from exocore_runtime.service import RuntimeService
from exocore_runtime.state_store import RuntimeStateStore


async def collect(service, binding_id, request):
    return [event async for event in service.stream_turn(binding_id, request)]


def request(*, request_id=None, thinking="auto", model="gemini-3.1-pro-preview", bootstrap=None):
    return TurnRequest(
        request_id=request_id or uuid4(),
        user_message="hello",
        requested_model_id=model,
        requested_thinking_level=thinking,
        runtime_mcp_tools=({"name": "memory_search", "eager": True, "max_call_seconds": None},),
        bootstrap_context=bootstrap,
    )


class CapabilityPolicyTests(unittest.TestCase):
    def test_every_thinking_level_resolves_to_its_agy_tier(self) -> None:
        expected = {
            "off": ("gemini-3.1-pro-low", "low"),
            "low": ("gemini-3.1-pro-low", "low"),
            "medium": ("gemini-3.1-pro-medium", "medium"),
            "auto": ("gemini-3.1-pro-medium", "medium"),
            "high": ("gemini-3.1-pro-high", "high"),
            "max": ("gemini-3.1-pro-high", "high"),
        }
        for thinking, pair in expected.items():
            with self.subTest(thinking=thinking):
                resolution = resolve_execution("gemini-3.1-pro-preview", thinking)
                self.assertEqual(
                    (resolution.provider_model_slug, resolution.effort), pair
                )
                self.assertEqual(resolution.resolver_policy_revision, "agy-gemini-tier-v3")

    def test_provider_slug_passthrough_preserves_slug_and_derives_xhigh(self) -> None:
        resolution = resolve_execution(
            "ownership-name-is-not-provider-specific",
            "off",
            provider_model_slug="gemini-4-hydrogen-xhigh",
        )
        self.assertEqual(resolution.provider_model_slug, "gemini-4-hydrogen-xhigh")
        self.assertEqual(resolution.effort, "xhigh")
        self.assertEqual(
            resolution.resolver_policy_revision,
            "agy-gemini-tier-v4",
        )
        self.assertEqual(
            resolution.process_options.provider_model_slug,
            "gemini-4-hydrogen-xhigh",
        )
        self.assertEqual(resolution.process_options.effort, "xhigh")

    def test_provider_slug_passthrough_rejects_unknown_effort_suffix(self) -> None:
        with self.assertRaises(ProviderAdapterError) as caught:
            resolve_execution(
                "gemini-4-hydrogen",
                "high",
                provider_model_slug="gemini-4-hydrogen-ultra",
            )
        self.assertEqual(caught.exception.code, "unsupported_requested_execution")
        self.assertEqual(caught.exception.status_code, 422)

    def test_gemini_model_names_map_by_rule(self) -> None:
        cases = {
            "gemini-3.1-pro-preview": "gemini-3.1-pro-high",
            "gemini-3.8-flash": "gemini-3.8-flash-high",
            "gemini-3.6-flash": "gemini-3.6-flash-high",
            # Only a terminal ``-preview`` is a release-channel suffix.
            "gemini-3-flash-preview": "gemini-3-flash-high",
            "gemini-3.7-flash-preview-x": "gemini-3.7-flash-preview-x-high",
        }
        for requested, slug in cases.items():
            with self.subTest(requested=requested):
                self.assertEqual(
                    resolve_execution(requested, "high").provider_model_slug,
                    slug,
                )

    def test_non_gemini_models_are_unsupported(self) -> None:
        for requested in ("claude-sonnet-4-6", "gpt-oss-120b", "deepseek-v4-flash", "gemini"):
            with self.subTest(requested=requested), self.assertRaisesRegex(
                Exception, "unsupported_requested_execution"
            ):
                resolve_execution(requested, "high")

    def test_agy_resolver_opts_out_of_the_neutral_sandbox_default(self) -> None:
        options = resolve_execution("gemini-3.1-pro-preview", "auto").process_options
        self.assertIs(options.sandbox, False)
        self.assertEqual(options.security_policy_revision, SECURITY_POLICY_REVISION)
        self.assertEqual(SECURITY_POLICY_REVISION, "agy-tool-perm-v7")
        # The provider-neutral default itself stays untouched.
        neutral = ProcessExecutionOptions(
            provider_model_slug="gemini-3.1-pro-high",
            effort="high",
            security_policy_revision=SECURITY_POLICY_REVISION,
            launch_environment_revision=LAUNCH_ENVIRONMENT_REVISION,
        )
        self.assertIs(neutral.sandbox, True)

    def test_generation_contract_structurally_excludes_execution_and_session(self) -> None:
        fields = set(GenerationSpec.model_fields)
        self.assertEqual(
            fields,
            {
                "schema_version",
                "runtime_kind",
                "bootstrap_fingerprint",
                "system_instructions",
                # CP3 (B-prime): project rules travel as their own frozen field
                # and are never concatenated into the system instructions.
                "project_rules",
                # Issue #153: provider-neutral tier & filesystem boundary policy.
                "tool_policy",
                # XinyiS7/ExoCore#191: one-shot background activity mode.
                "background_execution",
            },
        )
        forbidden = {
            "provider_session_id",
            "provider_model_id",
            "effort",
            "config_fingerprint",
            "session_policy_revision",
        }
        self.assertTrue(fields.isdisjoint(forbidden))
        with self.assertRaises(ValidationError):
            GenerationSpec(
                bootstrap_fingerprint="b",
                system_instructions="system",
                provider_session_id="forbidden",
            )


class RuntimeV2ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = RuntimeStateStore(Path(self.temp.name) / "runtime.sqlite3")
        self.provider = DeterministicFakeAdapter()
        self.service = RuntimeService(self.store, self.provider)
        self.binding_id = uuid4()
        self.spec = GenerationSpec(
            bootstrap_fingerprint="bootstrap",
            system_instructions="system",
        )

    async def asyncTearDown(self) -> None:
        await self.service.shutdown()
        self.temp.cleanup()

    async def test_put_is_state_only_and_first_owned_turn_orders_control_before_stdin(self) -> None:
        result = await self.service.ensure_generation(self.binding_id, self.spec)
        self.assertEqual(result.status, "starting")
        self.assertEqual(self.provider.process_spawns[str(self.binding_id)], 0)
        turn = request(bootstrap={"history": []})
        events = await collect(self.service, self.binding_id, turn)
        self.assertEqual(
            [event.event_type for event in events[:2]],
            ["generation_activated", "execution_resolved"],
        )
        self.assertEqual(self.provider.process_spawns[str(self.binding_id)], 1)
        self.assertEqual(self.provider.turn_sends[(str(self.binding_id), str(turn.request_id))], 1)
        self.assertLess(events[0].sequence, events[1].sequence)
        self.assertEqual(events[-1].terminal_status, "completed")
        durable = self.store.read_events(str(self.binding_id), str(turn.request_id))
        self.assertEqual(events, durable)

    async def test_generated_artifact_event_is_streamed_and_journaled(self) -> None:
        await self.service.ensure_generation(self.binding_id, self.spec)
        turn = request(bootstrap={"history": []})
        self.provider.set_behavior(str(turn.request_id), "artifact")
        events = await collect(self.service, self.binding_id, turn)
        artifact_events = [
            event for event in events if event.event_type == "artifact"
        ]
        self.assertEqual(len(artifact_events), 1)
        self.assertEqual(artifact_events[0].payload["outcome"], "ready")
        self.assertEqual(artifact_events[0].payload["artifact_ref"], "0" * 32)
        self.assertEqual(events[-1].terminal_status, "completed")
        self.assertEqual(
            events,
            self.store.read_events(str(self.binding_id), str(turn.request_id)),
        )

    async def test_completed_replay_and_observer_do_not_resolve_or_touch_process(self) -> None:
        await self.service.ensure_generation(self.binding_id, self.spec)
        turn = request(bootstrap={"history": []})
        first = await collect(self.service, self.binding_id, turn)
        resolver_before = self.provider.resolver_calls.copy()
        prepares_before = self.provider.process_prepares.copy()
        replay = await collect(self.service, self.binding_id, turn)
        self.assertEqual(first, replay)
        self.assertEqual(self.provider.resolver_calls, resolver_before)
        self.assertEqual(self.provider.process_prepares, prepares_before)
        self.assertEqual(self.provider.turn_sends[(str(self.binding_id), str(turn.request_id))], 1)

    async def test_observer_waits_without_resolver_or_process_mutation(self) -> None:
        await self.service.ensure_generation(self.binding_id, self.spec)
        turn = request(bootstrap={"history": []})
        self.provider.set_behavior(str(turn.request_id), "cancel_late")
        owner = asyncio.create_task(collect(self.service, self.binding_id, turn))
        key = (str(self.binding_id), str(turn.request_id))
        for _ in range(100):
            if self.provider.turn_sends[key]:
                break
            await asyncio.sleep(0.01)
        resolver_before = self.provider.resolver_calls.copy()
        prepares_before = self.provider.process_prepares.copy()
        observer = asyncio.create_task(collect(self.service, self.binding_id, turn))
        await asyncio.sleep(0.03)
        self.assertFalse(observer.done())
        self.assertEqual(self.provider.resolver_calls, resolver_before)
        self.assertEqual(self.provider.process_prepares, prepares_before)
        observer.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await observer
        await self.service.cancel(self.binding_id, turn.request_id)
        await owner

    async def test_same_effective_options_reuse_and_changed_options_respawn_same_session(self) -> None:
        await self.service.ensure_generation(self.binding_id, self.spec)
        first = request(thinking="auto", bootstrap={"history": []})
        await collect(self.service, self.binding_id, first)
        session = self.store.get_generation(str(self.binding_id)).provider_session_id
        second = request(thinking="high")
        await collect(self.service, self.binding_id, second)
        self.assertEqual(self.provider.process_spawns[str(self.binding_id)], 1)
        third = request(thinking="low")
        await collect(self.service, self.binding_id, third)
        self.assertEqual(self.provider.process_spawns[str(self.binding_id)], 2)
        self.assertEqual(self.provider.process_disposals[str(self.binding_id)], 1)
        self.assertEqual(
            self.store.get_generation(str(self.binding_id)).provider_session_id,
            session,
        )

    async def test_manifest_change_respawns_once_and_resumes_provider_session(self) -> None:
        await self.service.ensure_generation(self.binding_id, self.spec)
        first = request(bootstrap={"history": []})
        await collect(self.service, self.binding_id, first)
        session = self.store.get_generation(str(self.binding_id)).provider_session_id

        changed = request().model_copy(
            update={
                "runtime_mcp_tools": (
                    RuntimeMcpTool(name="memory_search", eager=True),
                    RuntimeMcpTool(
                        name="send_voice_msg",
                        eager=True,
                        max_call_seconds=45,
                    ),
                )
            }
        )
        await collect(self.service, self.binding_id, changed)

        self.assertEqual(self.provider.process_spawns[str(self.binding_id)], 2)
        self.assertEqual(self.provider.process_disposals[str(self.binding_id)], 1)
        self.assertEqual(
            self.store.get_generation(str(self.binding_id)).provider_session_id,
            session,
        )
        frozen = self.store.get_request(
            str(self.binding_id), str(changed.request_id)
        ).process_options
        self.assertIsNotNone(frozen.mcp_manifest_sha256)

    async def test_frozen_resolution_survives_owner_restart_without_resolver(self) -> None:
        await self.service.ensure_generation(self.binding_id, self.spec)
        turn = request(bootstrap={"history": []})
        payload_hash = self.service._request_hash(turn)
        record, _ = self.store.claim_request(
            str(self.binding_id),
            str(turn.request_id),
            payload_hash,
            turn.requested_model_id,
            turn.requested_thinking_level,
            "dead-owner",
        )
        resolution = self.provider.resolve_execution(
            turn.requested_model_id,
            turn.requested_thinking_level,
        )
        self.store.freeze_resolution(
            str(self.binding_id),
            str(turn.request_id),
            "dead-owner",
            resolution,
        )
        restarted_provider = DeterministicFakeAdapter()
        restarted = RuntimeService(RuntimeStateStore(self.store.path), restarted_provider)
        events = await collect(restarted, self.binding_id, turn)
        self.assertEqual(events[-1].terminal_status, "completed")
        self.assertEqual(sum(restarted_provider.resolver_calls.values()), 0)
        await restarted.shutdown()

    async def test_request_hash_includes_requested_model_thinking_and_provider_slug(self) -> None:
        base = request(request_id=uuid4(), thinking="auto", bootstrap={"history": []})
        changed_thinking = base.model_copy(update={"requested_thinking_level": "high"})
        changed_model = base.model_copy(update={"requested_model_id": "other-model"})
        changed_slug = base.model_copy(
            update={"requested_provider_model_slug": "gemini-4-hydrogen-xhigh"}
        )
        self.assertNotEqual(
            self.service._request_hash(base),
            self.service._request_hash(changed_thinking),
        )
        self.assertNotEqual(
            self.service._request_hash(base),
            self.service._request_hash(changed_model),
        )
        self.assertNotEqual(
            self.service._request_hash(base),
            self.service._request_hash(changed_slug),
        )


class ProcessOptionsCompatibilityTests(unittest.TestCase):
    def test_legacy_process_options_json_parses_without_migration(self) -> None:
        legacy = (
            '{"provider_model_slug":"gemini-3.1-pro-high","effort":"high",'
            '"sandbox":false,"security_policy_revision":"agy-tool-perm-v7",'
            '"profile_mode":"generation_private",'
            '"launch_environment_revision":"agy-isolated-env-v1"}'
        )
        options = ProcessExecutionOptions.model_validate_json(legacy)
        self.assertIsNone(options.mcp_manifest_sha256)


class FreshSchemaGateTests(unittest.TestCase):
    def test_existing_v2_store_adds_nullable_requested_provider_slug(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runtime.sqlite3"
            store = RuntimeStateStore(path)
            binding_id = str(uuid4())
            turn = request()
            store.ensure_generation(
                binding_id,
                GenerationSpec(
                    bootstrap_fingerprint="bootstrap",
                    system_instructions="system",
                ),
            )
            store.claim_request(
                binding_id,
                str(turn.request_id),
                "a" * 64,
                turn.requested_model_id,
                turn.requested_thinking_level,
                "owner",
            )
            connection = sqlite3.connect(path)
            try:
                connection.execute(
                    "ALTER TABLE requests DROP COLUMN requested_provider_model_slug"
                )
                connection.commit()
            finally:
                connection.close()

            reopened = RuntimeStateStore(path)
            record = reopened.get_request(binding_id, str(turn.request_id))
            self.assertIsNotNone(record)
            self.assertIsNone(record.requested_provider_model_slug)

    def test_provider_session_alias_is_rejected_across_bindings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = RuntimeStateStore(Path(temp_dir) / "runtime.sqlite3")
            spec = GenerationSpec(
                bootstrap_fingerprint="bootstrap",
                system_instructions="system",
            )
            first = str(uuid4())
            second = str(uuid4())
            store.ensure_generation(first, spec)
            store.ensure_generation(second, spec)
            store.activate_generation(first, "shared-session", str(uuid4()))
            with self.assertRaises(ConflictError):
                store.activate_generation(second, "shared-session", str(uuid4()))
            self.assertIsNone(store.get_generation(second).provider_session_id)

    def test_v1_schema_requires_explicit_reset(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runtime.sqlite3"
            connection = sqlite3.connect(path)
            connection.execute("CREATE TABLE generations(binding_id TEXT PRIMARY KEY)")
            connection.commit()
            connection.close()
            with self.assertRaises(StateResetRequiredError):
                RuntimeStateStore(path)


if __name__ == "__main__":
    unittest.main()
