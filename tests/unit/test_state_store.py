"""Delayed-cleanup candidate query: caller-owned clock, retired truth only."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from exocore_runtime.contracts import GenerationSpec
from exocore_runtime.state_store import RuntimeStateStore


def spec(runtime_kind="fake"):
    return GenerationSpec(
        runtime_kind=runtime_kind,
        bootstrap_fingerprint="bootstrap-1",
        system_instructions="system",
    )


def stamp(value: datetime) -> str:
    """Project a timezone-aware time onto SQLite CURRENT_TIMESTAMP text."""

    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class RetiredGenerationQueryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = RuntimeStateStore(Path(self.temp.name) / "runtime.sqlite3")
        self.cutoff = datetime(2026, 1, 8, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def add_generation(self, *, status, updated_at, runtime_kind="fake"):
        binding_id = str(uuid4())
        self.store.ensure_generation(binding_id, spec(runtime_kind))
        connection = sqlite3.connect(self.store.path)
        try:
            connection.execute(
                "UPDATE generations SET status = ?, updated_at = ? WHERE binding_id = ?",
                (status, updated_at, binding_id),
            )
            connection.commit()
        finally:
            connection.close()
        return binding_id

    def snapshot(self):
        connection = sqlite3.connect(self.store.path)
        try:
            return connection.execute(
                "SELECT binding_id, status, updated_at FROM generations ORDER BY binding_id"
            ).fetchall()
        finally:
            connection.close()

    def test_cutoff_boundary_is_inclusive_and_other_states_never_match(self):
        older = self.add_generation(
            status="retired", updated_at=stamp(self.cutoff - timedelta(seconds=1))
        )
        exact = self.add_generation(status="retired", updated_at=stamp(self.cutoff))
        younger = self.add_generation(
            status="retired", updated_at=stamp(self.cutoff + timedelta(seconds=1))
        )
        active = self.add_generation(status="active", updated_at="2020-01-01 00:00:00")
        failed = self.add_generation(status="failed", updated_at="2020-01-01 00:00:00")
        starting = self.add_generation(status="starting", updated_at="2020-01-01 00:00:00")

        records = self.store.retired_generations_older_than(self.cutoff)

        self.assertEqual([record.binding_id for record in records], [older, exact])
        for record in records:
            self.assertEqual(record.status, "retired")
        matched = {record.binding_id for record in records}
        for skipped in (younger, active, failed, starting):
            self.assertNotIn(skipped, matched)

    def test_query_never_mutates_generation_rows(self):
        self.add_generation(status="retired", updated_at="2026-01-01 00:00:00")
        before = self.snapshot()

        self.store.retired_generations_older_than(self.cutoff)

        self.assertEqual(self.snapshot(), before)

    def test_cutoff_is_normalized_to_utc(self):
        binding_id = self.add_generation(
            status="retired", updated_at="2026-01-08 12:00:00"
        )
        tokyo = timezone(timedelta(hours=9))

        records = self.store.retired_generations_older_than(
            datetime(2026, 1, 8, 21, 0, 0, tzinfo=tokyo)
        )

        self.assertEqual([record.binding_id for record in records], [binding_id])

    def test_cutoff_must_be_timezone_aware(self):
        with self.assertRaises(ValueError):
            self.store.retired_generations_older_than(datetime(2026, 1, 8, 12, 0, 0))
