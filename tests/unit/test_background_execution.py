"""Background generations: contract, body-free stream and SQLite-first cleanup (#191)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from fastapi.testclient import TestClient
from pydantic import ValidationError

from exocore_runtime.api import create_app, number_live_events
from exocore_runtime.config import RuntimeConfig
from exocore_runtime.contracts import (
    RUNTIME_CAPABILITIES,
    BackgroundExecutionSpec,
    GenerationSpec,
    RuntimeToolPolicy,
    TurnRequest,
    generation_identity,
)
from exocore_runtime.errors import ConflictError, InvalidRequestError
from exocore_runtime.providers.fake import DeterministicFakeAdapter
from exocore_runtime.service import RuntimeService
from exocore_runtime.state_store import RuntimeStateStore


TOKEN = "relay-token-canary-0123456789"
RELAY = {"tools_mode": "relay_only", "relay_url": "http://127.0.0.1:50123", "relay_token": TOKEN}
TOOL = {"name": "memory_search", "eager": True, "max_call_seconds": None}


def spec(background=None, **extra) -> GenerationSpec:
    return GenerationSpec(
        runtime_kind="fake",
        bootstrap_fingerprint="bootstrap-1",
        system_instructions="system",
        background_execution=background,
        **extra,
    )


def turn(*, tools=(), first=True) -> TurnRequest:
    return TurnRequest(
        request_id=uuid4(),
        user_message="prompt-canary",
        requested_model_id="gemini-3.1-pro-preview",
        requested_thinking_level="auto",
        runtime_mcp_tools=tools,
        bootstrap_context={} if first else None,
    )


class BackgroundContractTests(unittest.TestCase):
    def test_capability_is_announced_last(self) -> None:
        self.assertEqual(RUNTIME_CAPABILITIES[-1], "background_execution_v1")
        self.assertEqual(len(RUNTIME_CAPABILITIES), 9)

    def test_relay_shape_is_validated(self) -> None:
        BackgroundExecutionSpec(tools_mode="none")
        BackgroundExecutionSpec(**RELAY)
        for bad in (
            {"tools_mode": "none", "relay_url": RELAY["relay_url"]},
            {"tools_mode": "none", "relay_token": TOKEN},
            {"tools_mode": "relay_only"},
            {**RELAY, "relay_token": None},
            {**RELAY, "relay_url": "http://localhost:50123"},
            {**RELAY, "relay_url": "http://127.0.0.1:50123/"},
            {**RELAY, "relay_url": "http://u@127.0.0.1:50123"},
            {**RELAY, "relay_url": "http://127.0.0.1:80"},
            {**RELAY, "relay_url": "http://127.0.0.1:65536"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                BackgroundExecutionSpec(**bad)

    def test_only_native_pi_carries_the_g045_policy(self) -> None:
        def policy(tier: str) -> RuntimeToolPolicy:
            wide = tier == "g045"
            return RuntimeToolPolicy(
                agent_type=tier,
                read_roots=() if wide else ({"alias": "personal", "root": "C:/p"},),
                write_roots=(),
                allow_bash=wide,
                allow_edit=wide,
                allow_write_overwrite=wide,
                allow_append=not wide,
            )

        def build(kind, background, tool_policy=None):
            return GenerationSpec(
                runtime_kind=kind,
                bootstrap_fingerprint="b",
                system_instructions="s",
                background_execution=background,
                tool_policy=tool_policy,
            )

        native = {**RELAY, "tools_mode": "native_and_relay"}
        build("antigravity", native)
        with_policy = build("pi", native, policy("g045"))
        self.assertNotEqual(
            generation_identity(with_policy),
            generation_identity(build("pi", None, policy("g045"))),
        )
        for bad in (
            ("antigravity", native, policy("g045")),
            ("pi", native, None),
            ("pi", native, policy("standard")),
            ("pi", RELAY, policy("g045")),
            ("pi", {"tools_mode": "none"}, policy("g045")),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                build(*bad)
        with self.assertRaises(ValidationError):
            build("antigravity", {"tools_mode": "native_and_relay"})

    def test_identity_covers_the_mode_but_not_the_relay_transport(self) -> None:
        relay = generation_identity(spec(RELAY))
        moved = generation_identity(
            spec({**RELAY, "relay_url": "http://127.0.0.1:50999", "relay_token": "x" * 32})
        )
        self.assertEqual(relay, moved)
        self.assertEqual(
            len({relay, generation_identity(spec({"tools_mode": "none"})), generation_identity(spec())}),
            3,
        )

    def test_token_stays_out_of_repr(self) -> None:
        self.assertNotIn(TOKEN, repr(spec(RELAY)))


class BackgroundServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = RuntimeStateStore(Path(self.temp.name) / "runtime.sqlite3")
        self.provider = DeterministicFakeAdapter()
        self.service = RuntimeService(self.store, self.provider)

    async def asyncTearDown(self) -> None:
        await self.service.shutdown()
        self.temp.cleanup()

    async def ensure(self, background={"tools_mode": "none"}):
        binding = uuid4()
        await self.service.ensure_generation(
            binding, spec(BackgroundExecutionSpec(**background) if background else None)
        )
        return binding

    def execute(self, sql: str, *parameters) -> list[tuple]:
        connection = sqlite3.connect(self.store.path)
        try:
            rows = connection.execute(sql, parameters).fetchall()
            connection.commit()
            return rows
        finally:
            connection.close()

    def age(self, binding, minutes: int) -> None:
        value = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.execute(
            "UPDATE generations SET updated_at = ? WHERE binding_id = ?", value, str(binding)
        )
        self.execute(
            "UPDATE requests SET updated_at = ? WHERE binding_id = ?", value, str(binding)
        )

    async def live(self, binding, request) -> list:
        self.service.preflight_turn(binding, request)
        return [
            event
            async for event in number_live_events(self.service.stream_turn(binding, request))
        ]

    async def test_text_reaches_the_stream_but_never_sqlite(self) -> None:
        binding = await self.ensure()
        events = await self.live(binding, turn())
        self.assertEqual([e.sequence for e in events], list(range(1, len(events) + 1)))
        text = "".join(e.payload["text"] for e in events if e.event_type == "content_delta")
        self.assertEqual(text, "fake-content")
        self.assertEqual([e.event_type for e in events].count("done"), 1)
        self.assertEqual(events[-1].event_type, "done")

        stored = self.execute("SELECT event_type, payload_json FROM events ORDER BY sequence")
        self.assertIn("done", [row[0] for row in stored])
        self.assertIn("usage", [row[0] for row in stored])
        connection = sqlite3.connect(self.store.path)
        try:
            dump = "\n".join(connection.iterdump())
        finally:
            connection.close()
        for canary in ("fake-content", "fake-thinking", "prompt-canary"):
            self.assertNotIn(canary, dump)

    async def test_cancel_after_text_ends_the_live_stream_once(self) -> None:
        binding = await self.ensure()
        request = turn()
        self.provider.set_behavior(str(request.request_id), "gated_eof")
        events = []
        seen_text = asyncio.Event()

        async def consume() -> None:
            async for event in number_live_events(self.service.stream_turn(binding, request)):
                events.append(event)
                if event.event_type == "thinking_delta":
                    seen_text.set()

        consumer = asyncio.create_task(consume())
        await asyncio.wait_for(seen_text.wait(), 5)
        await self.service.cancel(binding, request.request_id)
        self.provider.release_stream(str(request.request_id))
        await asyncio.wait_for(consumer, 5)

        self.assertEqual([e.sequence for e in events], list(range(1, len(events) + 1)))
        terminals = [e for e in events if e.event_type in {"done", "error"}]
        self.assertEqual(len(terminals), 1)
        self.assertIs(events[-1], terminals[0])
        self.assertEqual(
            self.store.get_request(str(binding), str(request.request_id)).status, "cancelled"
        )

    async def test_a_finished_background_turn_is_not_replayed(self) -> None:
        binding = await self.ensure()
        request = turn()
        await self.live(binding, request)
        with self.assertRaises(ConflictError):
            self.service.preflight_turn(binding, request)

    async def test_manifest_emptiness_follows_the_mode(self) -> None:
        cases = (
            ({"tools_mode": "none"}, (), True),
            ({"tools_mode": "none"}, (TOOL,), False),
            (RELAY, (TOOL,), True),
            (RELAY, (), False),
            (None, (TOOL,), True),
            (None, (), False),
        )
        for background, tools, accepted in cases:
            with self.subTest(background=background, tools=len(tools)):
                binding = await self.ensure(background)
                if accepted:
                    self.service.preflight_turn(binding, turn(tools=tools))
                else:
                    with self.assertRaises(InvalidRequestError):
                        self.service.preflight_turn(binding, turn(tools=tools))

    async def test_startup_collects_every_leftover_and_no_new_generation(self) -> None:
        # A row whose staging never ran is all SQLite has: no files, no metadata.
        half_built, retired, foreground = uuid4(), await self.ensure(), await self.ensure(None)
        self.store.ensure_generation(str(half_built), spec({"tools_mode": "none"}))
        await self.service.retire(retired, "run_finished")

        self.service.start_maintenance()
        fresh = await self.ensure()
        for _ in range(500):
            if self.provider.cleanup_background_calls[str(retired)]:
                break
            await asyncio.sleep(0.001)
        await asyncio.sleep(0)

        for binding in (half_built, retired):
            record = self.store.get_generation(str(binding))
            self.assertEqual(record.status, "retired")
            self.assertEqual(self.provider.cleanup_background_calls[str(binding)], 1)
        for binding in (fresh, foreground):
            self.assertEqual(self.store.get_generation(str(binding)).status, "starting")
            self.assertEqual(self.provider.cleanup_background_calls[str(binding)], 0)

    async def test_running_scan_takes_idle_and_retired_rows_only(self) -> None:
        idle, recent, busy, retired = [await self.ensure() for _ in range(4)]
        self.store.claim_request(str(busy), str(uuid4()), "a" * 64, "model", "auto", "owner")
        for binding in (idle, busy):
            self.age(binding, 61)
        await self.service.retire(retired, "run_finished")

        await self.service._background_round()

        collected = {
            row[0]
            for row in self.execute(
                "SELECT binding_id FROM generations WHERE retired_reason = 'ephemeral_gc'"
            )
        }
        self.assertEqual(collected, {str(idle), str(retired)})
        self.assertEqual(self.store.get_generation(str(recent)).status, "starting")
        self.assertEqual(self.store.get_generation(str(busy)).status, "starting")

    async def test_failed_delete_is_retried_and_a_collected_row_is_not(self) -> None:
        binding = await self.ensure()
        await self.service.retire(binding, "run_finished")
        self.provider.fail_cleanup_retired(str(binding))
        with self.assertLogs("exocore_runtime.service", level="WARNING"):
            await self.service._background_round()
        self.provider._cleanup_retired_failures.clear()
        await self.service._background_round()
        await self.service._background_round()
        self.assertEqual(self.provider.cleanup_background_calls[str(binding)], 2)

    async def test_an_existing_database_gains_the_column_as_foreground(self) -> None:
        binding = await self.ensure(None)
        self.execute("ALTER TABLE generations DROP COLUMN execution_mode")
        reopened = RuntimeStateStore(self.store.path)
        self.assertEqual(reopened.get_generation(str(binding)).execution_mode, "foreground")
        self.assertEqual(reopened.background_generations(), [])


class BackgroundHttpTests(unittest.TestCase):
    def test_ndjson_is_numbered_from_one_without_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            store = RuntimeStateStore(root / "runtime.sqlite3")
            config = RuntimeConfig(
                host="127.0.0.1",
                port=8766,
                token="v2-test-token",
                state_path=store.path,
                provider_data_root=root / "providers",
            )
            headers = {"Authorization": "Bearer v2-test-token"}
            with TestClient(create_app(config, DeterministicFakeAdapter(), store)) as client:
                binding = uuid4()
                created = client.put(
                    f"/v2/generations/{binding}",
                    headers=headers,
                    json=spec({"tools_mode": "none"}).model_dump(mode="json"),
                )
                self.assertEqual(created.status_code, 200)
                response = client.post(
                    f"/v2/generations/{binding}/turns",
                    headers=headers,
                    json=turn().model_dump(mode="json"),
                )
            self.assertEqual(response.status_code, 200, response.text)
            events = [json.loads(line) for line in response.text.splitlines()]
            self.assertIn("content_delta", [e["event_type"] for e in events])
            self.assertEqual(
                [e["sequence"] for e in events], list(range(1, len(events) + 1))
            )


if __name__ == "__main__":
    unittest.main()
