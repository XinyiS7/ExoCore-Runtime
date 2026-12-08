"""Deterministic fake Pi RPC executable for unit and integration tests (Issue #153)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

from exocore_runtime.providers.ephemeral_mailbox import consume_for_hook


def _parse_flag(argv: list[str], name: str) -> str | None:
    for idx, item in enumerate(argv):
        if item == name and idx + 1 < len(argv):
            return argv[idx + 1]
    return None


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> None:
    argv = sys.argv[1:]
    provider = _parse_flag(argv, "--provider") or "openai-codex"
    model_id = _parse_flag(argv, "--model") or "gpt-5.6-sol"
    thinking = _parse_flag(argv, "--thinking") or "medium"
    session_dir = _parse_flag(argv, "--session-dir")
    session_id = _parse_flag(argv, "--session-id")
    session_arg = _parse_flag(argv, "--session")

    record_path = os.environ.get("FAKE_PI_RECORD_PATH")
    if record_path:
        with Path(record_path).open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "argv": argv,
                        "cwd": os.getcwd(),
                        "permissions_path": os.environ.get("EXOCORE_PI_PERMISSIONS_PATH"),
                        "mcp_config_path": os.environ.get("EXOCORE_PI_MCP_CONFIG_PATH"),
                        "active_turn_roots_path": os.environ.get("EXOCORE_PI_ACTIVE_TURN_ROOTS_PATH"),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

    session_file: Path | None = None
    if session_arg:
        session_file = Path(session_arg)
        if session_file.is_file():
            first = json.loads(session_file.read_text(encoding="utf-8").splitlines()[0])
            session_id = first.get("id", session_id or "resumed-session")
        else:
            session_id = session_id or "missing-session"
    else:
        session_id = session_id or "fake-pi-session-1"

    override_session_id = os.environ.get("FAKE_PI_SESSION_ID_OVERRIDE")
    if override_session_id:
        session_id = override_session_id

    available_models_raw = os.environ.get("FAKE_PI_AVAILABLE_MODELS")
    if available_models_raw:
        available_models = json.loads(available_models_raw)
    else:
        available_models = [
            {
                "provider": provider,
                "id": model_id,
                "reasoning": True,
                "input": ["text", "image"],
            }
        ]

    delay_seconds = float(os.environ.get("FAKE_PI_DELAY_SECONDS", "0"))
    aborted = False

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        cmd = json.loads(line)
        cmd_id = cmd.get("id")
        cmd_type = cmd.get("type")

        if cmd_type == "get_state":
            _emit(
                {
                    "id": cmd_id,
                    "type": "response",
                    "command": "get_state",
                    "success": True,
                    "data": {
                        "sessionId": session_id,
                        "sessionFile": str(session_file) if session_file and session_file.is_file() else None,
                        "thinkingLevel": thinking,
                        "isStreaming": False,
                        "isCompacting": False,
                        "steeringMode": "one-at-a-time",
                        "followUpMode": "one-at-a-time",
                        "autoCompactionEnabled": False,
                        "messageCount": 0,
                        "pendingMessageCount": 0,
                    },
                }
            )
            continue

        if cmd_type == "get_available_models":
            _emit(
                {
                    "id": cmd_id,
                    "type": "response",
                    "command": "get_available_models",
                    "success": True,
                    "data": {"models": available_models},
                }
            )
            continue

        if cmd_type == "clear_queue":
            _emit(
                {
                    "id": cmd_id,
                    "type": "response",
                    "command": "clear_queue",
                    "success": True,
                    "data": {"steering": [], "followUp": []},
                }
            )
            continue

        if cmd_type == "abort":
            aborted = True
            _emit({"id": cmd_id, "type": "response", "command": "abort", "success": True})
            _emit({"type": "agent_settled", "aborted": True})
            continue

        if cmd_type == "prompt":
            _emit(
                {
                    "id": cmd_id,
                    "type": "response",
                    "command": "prompt",
                    "success": True,
                    "data": {"disposition": "accepted"},
                }
            )
            mailbox_root = os.environ.get("EXOCORE_PI_MAILBOX_ROOT")
            if mailbox_root and os.environ.get("FAKE_PI_SKIP_MAILBOX") != "1":
                consume_for_hook(Path(mailbox_root))

            if session_file is None and session_dir:
                sdir = Path(session_dir)
                sdir.mkdir(parents=True, exist_ok=True)
                session_file = sdir / f"{session_id}.jsonl"
                session_file.write_text(
                    json.dumps({"type": "session", "id": session_id}) + "\n",
                    encoding="utf-8",
                )

            if delay_seconds > 0:
                time.sleep(delay_seconds)
                if aborted:
                    continue

            roots_path = os.environ.get("EXOCORE_PI_ACTIVE_TURN_ROOTS_PATH")
            if record_path and roots_path:
                snapshot = None
                rp = Path(roots_path)
                if rp.is_file():
                    snapshot = json.loads(rp.read_text(encoding="utf-8"))
                with Path(record_path).open("a", encoding="utf-8") as handle:
                    handle.write(
                        json.dumps({"turn_active_roots": snapshot}, ensure_ascii=False)
                        + "\n"
                    )

            images = cmd.get("images") or []
            _emit(
                {
                    "type": "message_update",
                    "assistantMessageEvent": {
                        "type": "thinking_delta",
                        "delta": "pi-thinking",
                    },
                }
            )
            _emit(
                {
                    "type": "tool_execution_start",
                    "toolCallId": "tc-1",
                    "toolName": "mcp__exocore_memory__memory_search",
                    "args": {"secret_arg": "never-forward"},
                }
            )
            _emit(
                {
                    "type": "tool_execution_end",
                    "toolCallId": "tc-1",
                    "toolName": "mcp__exocore_memory__memory_search",
                    "result": {"secret_result": "never-forward"},
                    "isError": False,
                }
            )
            reply_text = f"pi-ok images={len(images)} msg={cmd.get('message', '')[:40]}"
            _emit(
                {
                    "type": "message_update",
                    "assistantMessageEvent": {
                        "type": "text_delta",
                        "delta": reply_text,
                    },
                }
            )
            stop_reason = os.environ.get("FAKE_PI_STOP_REASON", "stop")
            _emit(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "stopReason": stop_reason,
                        "usage": {
                            "input": 100,
                            "output": 40,
                            "reasoning": 15,
                            "cacheRead": 50,
                            "totalTokens": 140,
                        },
                    },
                }
            )
            _emit({"type": "agent_settled", "aborted": False})


if __name__ == "__main__":
    main()
