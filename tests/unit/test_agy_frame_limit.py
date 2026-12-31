"""Frame limit and between-turn stderr at the queue level (XinyiS7/ExoCore#80)."""

import asyncio
from types import SimpleNamespace
import unittest

from exocore_runtime.errors import ProviderAdapterError
from exocore_runtime.providers.antigravity.process import (
    _FRAME_OVERSIZE,
    AgyProcessConfig,
    AgyProcessSupervisor,
)

_PROCESS_LOGGER = "exocore_runtime.providers.antigravity.process"


def drain(queue: asyncio.Queue) -> list:
    return [queue.get_nowait() for _ in range(queue.qsize())]


class PumpClosingMarkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_oversize_line_ends_the_stream_with_one_marker_and_no_eof(self) -> None:
        reader = asyncio.StreamReader(limit=16)
        reader.feed_data(b"ok\n" + b"x" * 64 + b"\n" + b"after\n")
        reader.feed_eof()
        queue: asyncio.Queue = asyncio.Queue()

        await AgyProcessSupervisor._pump("stdout", reader, queue)

        items = drain(queue)
        self.assertEqual(items[:-1], [("stdout", b"ok\n")])
        self.assertEqual(items[-1][0], "stdout")
        self.assertIs(items[-1][1], _FRAME_OVERSIZE)

    async def test_normal_eof_still_sends_exactly_one_none(self) -> None:
        reader = asyncio.StreamReader(limit=16)
        reader.feed_data(b"ok\n")
        reader.feed_eof()
        queue: asyncio.Queue = asyncio.Queue()

        await AgyProcessSupervisor._pump("stderr", reader, queue)

        self.assertEqual(drain(queue), [("stderr", b"ok\n"), ("stderr", None)])


class BetweenTurnOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.supervisor = object.__new__(AgyProcessSupervisor)
        self.supervisor.config = AgyProcessConfig(
            command_prefix=("agy",), diagnostic_secret_values=("SECRET-CANARY",)
        )
        self.session = SimpleNamespace(
            queue=asyncio.Queue(), layout=SimpleNamespace(binding_id="binding-1", background=None)
        )

    def test_stderr_lines_are_dropped_with_one_redacted_warning(self) -> None:
        for line in (b"first SECRET-CANARY\n", b"second\n", b"third\n"):
            self.session.queue.put_nowait(("stderr", line))
        self.session.queue.put_nowait(("stderr", None))

        with self.assertLogs(_PROCESS_LOGGER, "WARNING") as logs:
            self.supervisor._reject_unsolicited_output(self.session)

        self.assertEqual(self.session.queue.qsize(), 0)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("binding_id=binding-1", logs.output[0])
        self.assertIn("first [REDACTED] (+2 more)", logs.output[0])
        self.assertNotIn("SECRET-CANARY", logs.output[0])

    def test_oversize_before_the_next_request_ends_the_generation(self) -> None:
        self.session.queue.put_nowait(("stderr", _FRAME_OVERSIZE))

        with self.assertRaises(ProviderAdapterError) as raised:
            self.supervisor._reject_unsolicited_output(self.session)

        self.assertEqual(raised.exception.code, "agy_frame_oversize")
        self.assertEqual(raised.exception.terminal_status, "indeterminate")
        self.assertTrue(raised.exception.fatal_generation)

    def test_stdout_between_turns_stays_fatal(self) -> None:
        self.session.queue.put_nowait(("stderr", b"noise\n"))
        self.session.queue.put_nowait(("stdout", b"{}\n"))

        with self.assertLogs(_PROCESS_LOGGER, "WARNING"):
            with self.assertRaises(ProviderAdapterError) as raised:
                self.supervisor._reject_unsolicited_output(self.session)

        self.assertEqual(raised.exception.code, "agy_unsolicited_output")


if __name__ == "__main__":
    unittest.main()
