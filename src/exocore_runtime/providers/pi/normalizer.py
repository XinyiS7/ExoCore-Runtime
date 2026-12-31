"""Strict Pi RPC NDJSON parsing and v2 ProviderEvent normalization (Issue #153)."""

from __future__ import annotations

import json
from typing import Any

from exocore_runtime.contracts import ProviderEvent
from exocore_runtime.errors import ProviderAdapterError
from exocore_runtime.providers.mcp_policy import MCP_SERVER_NAME



def parse_rpc_line(line: bytes) -> dict[str, Any]:
    """Decode one strict UTF-8 JSON object frame from Pi RPC stdout."""

    if not line or not line.strip():
        raise ProviderAdapterError("pi_empty_stdout", terminal_status="indeterminate")
    try:
        decoded = line.decode("utf-8", errors="strict")
        payload = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderAdapterError(
            "pi_malformed_ndjson",
            terminal_status="indeterminate",
        ) from exc
    if not isinstance(payload, dict):
        raise ProviderAdapterError("pi_malformed_ndjson", terminal_status="indeterminate")
    return payload


def project_pi_tool_name(
    raw_tool_name: str,
    active_mcp_tool_names: frozenset[str],
    server_name: str = MCP_SERVER_NAME,
) -> str:
    """Restore an ExoCore MCP short name when present in the active manifest."""

    # Pi registers MCP tools as ``mcp__<server_with_underscores>__<tool>``.
    prefix = f"mcp__{server_name.replace('-', '_')}__"
    if raw_tool_name.startswith(prefix):
        short_name = raw_tool_name[len(prefix) :]
        if short_name in active_mcp_tool_names:
            return short_name
    return raw_tool_name


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


class PiTurnNormalizer:
    """Consumes Pi RPC events for one active turn until ``agent_settled``."""

    def __init__(
        self,
        active_mcp_tool_names: tuple[str, ...] = (),
        mcp_server_name: str = MCP_SERVER_NAME,
    ) -> None:
        self.mcp_server_name = mcp_server_name
        self.active_mcp_tool_names = frozenset(active_mcp_tool_names)
        self.settled = False
        self.aborted = False
        self._last_stop_reason: str | None = None
        self._tool_step_indices: dict[str, int] = {}
        self._next_step_index = 1
        self._assistant_usage_by_index: list[dict[str, int]] = []

    def consume(self, payload: dict[str, Any]) -> list[ProviderEvent]:
        if self.settled:
            raise ProviderAdapterError(
                "pi_event_after_settled",
                terminal_status="indeterminate",
            )
        event_type = payload.get("type")
        if event_type == "message_update":
            return self._consume_message_update(payload)
        if event_type == "tool_execution_start":
            return self._consume_tool_start(payload)
        if event_type == "tool_execution_end":
            return self._consume_tool_end(payload)
        if event_type == "message_end":
            self._consume_message_end(payload)
            return []
        if event_type == "agent_settled":
            return self._consume_agent_settled(payload)
        # Non-terminal lifecycle / framing events that carry no v2 delta.
        return []

    def _consume_message_update(self, payload: dict[str, Any]) -> list[ProviderEvent]:
        delta_event = payload.get("assistantMessageEvent")
        if not isinstance(delta_event, dict):
            return []
        delta_type = delta_event.get("type")
        delta_text = delta_event.get("delta")
        if not isinstance(delta_text, str) or not delta_text:
            return []
        if delta_type == "text_delta":
            return [ProviderEvent(event_type="content_delta", payload={"text": delta_text})]
        if delta_type == "thinking_delta":
            return [ProviderEvent(event_type="thinking_delta", payload={"text": delta_text})]
        return []

    def _consume_tool_start(self, payload: dict[str, Any]) -> list[ProviderEvent]:
        raw_name = payload.get("toolName")
        if not isinstance(raw_name, str) or not (1 <= len(raw_name) <= 100):
            raise ProviderAdapterError("pi_malformed_tool_event", terminal_status="indeterminate")
        tool_call_id = payload.get("toolCallId")
        step_index = self._step_index_for(tool_call_id)
        return [
            ProviderEvent(
                event_type="lifecycle",
                payload={
                    "step_index": step_index,
                    "step_type": "tool",
                    "state": "ACTIVE",
                    "category": "provider_tool",
                    "tool_name": project_pi_tool_name(
                        raw_name, self.active_mcp_tool_names, self.mcp_server_name
                    ),
                },
            )
        ]

    def _consume_tool_end(self, payload: dict[str, Any]) -> list[ProviderEvent]:
        raw_name = payload.get("toolName")
        if not isinstance(raw_name, str) or not (1 <= len(raw_name) <= 100):
            raise ProviderAdapterError("pi_malformed_tool_event", terminal_status="indeterminate")
        tool_call_id = payload.get("toolCallId")
        step_index = self._step_index_for(tool_call_id)
        is_error = bool(payload.get("isError"))
        return [
            ProviderEvent(
                event_type="lifecycle",
                payload={
                    "step_index": step_index,
                    "step_type": "tool",
                    "state": "ERROR" if is_error else "DONE",
                    "category": "provider_tool",
                    "tool_name": project_pi_tool_name(
                        raw_name, self.active_mcp_tool_names, self.mcp_server_name
                    ),
                    "outcome": "tool_error" if is_error else "tool_completed",
                },
            )
        ]

    def _consume_message_end(self, payload: dict[str, Any]) -> None:
        message = payload.get("message")
        if not isinstance(message, dict):
            return
        if message.get("role") != "assistant":
            return
        stop_reason = message.get("stopReason")
        if isinstance(stop_reason, str) and stop_reason:
            self._last_stop_reason = stop_reason
        usage = self._project_usage(message.get("usage"))
        if usage:
            self._assistant_usage_by_index.append(usage)

    def _consume_agent_settled(self, payload: dict[str, Any]) -> list[ProviderEvent]:
        self.settled = True
        self.aborted = bool(payload.get("aborted"))
        events: list[ProviderEvent] = []
        if self._assistant_usage_by_index:
            aggregated: dict[str, int] = {}
            for entry in self._assistant_usage_by_index:
                for key, value in entry.items():
                    aggregated[key] = aggregated.get(key, 0) + value
            if aggregated:
                events.append(ProviderEvent(event_type="usage", payload=aggregated))
        if self.aborted or self._last_stop_reason == "aborted":
            events.append(
                ProviderEvent(
                    event_type="error",
                    payload={"code": "pi_turn_aborted"},
                    terminal_status="failed",
                )
            )
            return events
        if self._last_stop_reason == "error":
            events.append(
                ProviderEvent(
                    event_type="error",
                    payload={"code": "pi_result_error"},
                    terminal_status="failed",
                )
            )
            return events
        finish_reason = self._last_stop_reason or "stop"
        events.append(
            ProviderEvent(
                event_type="done",
                payload={"finish_reason": finish_reason},
            )
        )
        return events

    def _step_index_for(self, tool_call_id: object) -> int:
        if isinstance(tool_call_id, str) and tool_call_id:
            existing = self._tool_step_indices.get(tool_call_id)
            if existing is not None:
                return existing
            assigned = self._next_step_index
            self._next_step_index += 1
            self._tool_step_indices[tool_call_id] = assigned
            return assigned
        assigned = self._next_step_index
        self._next_step_index += 1
        return assigned

    @staticmethod
    def _project_usage(raw: object) -> dict[str, int]:
        if not isinstance(raw, dict):
            return {}
        input_tokens = _non_negative_int(raw.get("input"))
        raw_output = _non_negative_int(raw.get("output"))
        cache_read = _non_negative_int(raw.get("cacheRead"))
        total_tokens = _non_negative_int(raw.get("totalTokens"))
        reasoning = _non_negative_int(
            raw.get("reasoning") if "reasoning" in raw else raw.get("thinking")
        )

        projected: dict[str, int] = {}
        if input_tokens is not None:
            projected["input_tokens"] = input_tokens
        if reasoning is not None:
            projected["thinking_tokens"] = reasoning
        if raw_output is not None:
            # Frozen Spec §3.4: avoid double-counting reasoning inside output_tokens.
            projected["output_tokens"] = (
                max(0, raw_output - reasoning) if reasoning is not None else raw_output
            )
        if cache_read is not None:
            projected["cache_read_tokens"] = cache_read
        if total_tokens is not None:
            projected["total_tokens"] = total_tokens
        return projected
