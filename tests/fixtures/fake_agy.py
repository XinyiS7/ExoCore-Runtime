"""Deterministic official-shaped AGY executable fixture. Never imports product code."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

# Every helper process this fixture spawns must stay windowless on Windows.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def evidence(kind, **fields):
    path = os.environ.get("FAKE_AGY_EVIDENCE")
    if not path:
        return
    safe = {"kind": kind, "pid": os.getpid(), **fields}
    with Path(path).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(safe, sort_keys=True, separators=(",", ":")) + "\n")


def argument_value(name, default=None):
    try:
        return sys.argv[sys.argv.index(name) + 1]
    except (ValueError, IndexError):
        return default


def run_hook(conversation_id):
    if os.environ.get("FAKE_AGY_SCENARIO") == "no_receipt":
        return {}
    home = Path(os.environ["HOME"])
    hooks_path = home / ".gemini" / "config" / "hooks.json"
    hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
    entry = hooks["exocore-runtime-ephemeral"]["PreInvocation"][0]
    command = entry["command"]
    completed = subprocess.run(
        command,
        shell=True,
        cwd=hooks_path.parent,
        input=json.dumps(
            {
                "conversationId": conversation_id,
                "workspacePaths": [os.getcwd()],
                "transcriptPath": "fixture-private-transcript",
                "artifactDirectoryPath": "fixture-artifacts",
                "modelName": argument_value("--model"),
                "invocationNum": 1,
                "initialNumSteps": 0,
            }
        ),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=10,
        check=False,
        creationflags=NO_WINDOW,
    )
    evidence(
        "hook",
        exit_code=completed.returncode,
        stderr_bytes=len(completed.stderr.encode("utf-8")),
    )
    if completed.returncode != 0:
        return {}
    return json.loads(completed.stdout)


def quota_response():
    return {
        "conversation_id": "",
        "status": "SUCCESS",
        "response": "",
        "duration_seconds": 0,
        "num_turns": 0,
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "thinking_tokens": 0,
            "cache_read_tokens": 0,
            "total_tokens": 0,
        },
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"window": "weekly", "remaining_fraction": 0.84},
                            {"window": "5h", "remaining_fraction": 0.93},
                        ],
                    }
                ]
            },
        },
    }


# Server-side withdrawal of the 3.1 Pro model, observed only after the first
# spawn attempt: the preflight ``models`` call still lists it, the spawn is
# rejected on stderr, and later ``models`` calls no longer list it. The
# withdrawal is model-wide, so it covers every tier slug of that model.
WITHDRAWN_MODEL = "gemini-3.1-pro"
WITHDRAWAL_SCENARIOS = {"model_withdrawn", "model_withdrawn_refresh_fails"}
ANSWER_ERROR_SCENARIOS = {
    "answer_error_recovered_synthetic",
    "answer_error_exhausted_synthetic",
    "answer_error_eof_synthetic",
}
NO_ANSWER_SCENARIOS = {
    "result_error_no_text",
    "answer_error_exhausted_synthetic",
    "quota_stderr_result_error",
}
RESULT_ERROR_SCENARIOS = NO_ANSWER_SCENARIOS | {"result_error"}
INIT_STDERR_SCENARIOS = WITHDRAWAL_SCENARIOS | {"init_stderr_model_listed"}


# Turn stderr scenarios hand ordering to the test: stdout and stderr are two
# pipes, so a line written to one is not ordered against the other. After the
# stderr write the fixture waits for the test's release file, which the test
# creates only once the Runtime has recorded that stderr line.
STDERR_HANDSHAKE_SCENARIOS = {
    "stderr_then_answer",
    "quota_stderr_result_error",
    "stderr_then_eof",
    "stderr_flood",
}
OVERSIZE_LINE = "x" * (8 * 1024 + 1)


def wait_for_release(variable="FAKE_AGY_RELEASE"):
    release_path = Path(os.environ[variable])
    deadline = time.monotonic() + 10
    while not release_path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    release_path.unlink(missing_ok=True)


def withdrawn_marker() -> Path:
    raw = os.environ.get("FAKE_AGY_WITHDRAWN_MARKER")
    if not raw:
        raise SystemExit("FAKE_AGY_WITHDRAWN_MARKER is required for withdrawal scenarios")
    return Path(raw)


def quota_retry_marker() -> Path:
    raw = os.environ.get("FAKE_AGY_QUOTA_MARKER")
    if not raw:
        raise SystemExit("FAKE_AGY_QUOTA_MARKER is required for the quota_retry scenario")
    return Path(raw)


def signed_out_1_6(scenario):
    # AGY 1.6.x treats a profile without this empty marker under
    # USERPROFILE as signed out (XinyiS7/ExoCore#178 Gate 0).
    if scenario != "version_1_6_1":
        return False
    profile = Path(os.environ["USERPROFILE"])
    return not (profile / ".gemini" / "antigravity-unified-session").is_file()


def main():
    scenario = os.environ.get("FAKE_AGY_SCENARIO", "normal")
    if "--version" in sys.argv:
        evidence("version", argv=sys.argv[1:], cwd=os.getcwd())
        if scenario == "version_timeout":
            time.sleep(60)
            return 0
        if scenario == "version_stderr":
            print("fixture version warning", file=sys.stderr)
        if scenario == "version_1_2_4":
            print("1.2.4")
            return 0
        if scenario == "version_1_3_0":
            print("1.3.0")
            return 0
        if scenario == "version_1_3_9":
            print("1.3.9")
            return 0
        if scenario == "version_1_5_0":
            print("1.5.0")
            return 0
        if scenario == "version_1_5_9":
            print("1.5.9")
            return 0
        if scenario == "version_1_5_12":
            print("1.5.12")
            return 0
        if scenario == "version_1_5_19":
            # The production CLI line at XinyiS7/ExoCore#80 CP1.
            print("1.5.19")
            return 0
        if scenario == "version_1_6_1":
            # The production CLI line at XinyiS7/ExoCore#178.
            print("1.6.1")
            return 0
        if scenario == "bad_version":
            # Stamps the first version outside the accepted envelope. The gate
            # is an exclusive minor bound, so this must stay one minor above
            # the newest accepted line (1.6.x -> 1.7.0).
            print("1.7.0")
            return 0
        # The envelope floor: the first line whose retried turn ends SUCCESS.
        print("1.5.13")
        return 0
    if "models" in sys.argv:
        evidence("models", argv=sys.argv[1:], cwd=os.getcwd())
        if signed_out_1_6(scenario):
            print("Please sign in to view available models", file=sys.stderr)
            return 1
        if scenario == "models_missing":
            return 7
        if scenario == "models_progress_stderr":
            print("Fetching available models...", file=sys.stderr)
        if scenario == "models_invalid_stdout":
            print("INVALID MODEL OUTPUT")
            return 0
        withdrawn = scenario in WITHDRAWAL_SCENARIOS and withdrawn_marker().exists()
        if withdrawn and scenario == "model_withdrawn_refresh_fails":
            return 7
        print("gemini-3.8-flash-high   Gemini 3.8 Flash (High)")
        print("gemini-3.8-flash-medium Gemini 3.8 Flash (Medium)")
        print("gemini-3.8-flash-low    Gemini 3.8 Flash (Low)")
        print("gemini-4-hydrogen-high   Gemini 4 Hydrogen (High)")
        print("gemini-4-hydrogen-xhigh  Gemini 4 Hydrogen (XHigh)")
        print("gemini-4-hydrogen-medium Gemini 4 Hydrogen (Medium)")
        print("gemini-4-hydrogen-low    Gemini 4 Hydrogen (Low)")
        print("gemini-3.6-flash-high   Gemini 3.6 Flash (High)")
        if not withdrawn:
            print("gemini-3.1-pro-high     Gemini 3.1 Pro (High)")
            print("gemini-3.1-pro-medium   Gemini 3.1 Pro (Medium)")
            print("gemini-3.1-pro-low      Gemini 3.1 Pro (Low)")
        return 0
    if argument_value("-p") == "/quota":
        evidence("quota", argv=sys.argv[1:], cwd=os.getcwd())
        if signed_out_1_6(scenario):
            print("Please sign in to view quota", file=sys.stderr)
            return 1
        if scenario == "auth_missing":
            return 7
        if scenario == "quota_stderr":
            print("fixture quota warning", file=sys.stderr)
        if scenario == "quota_retry":
            # Cross-process state: every probe attempt is a fresh process, so the
            # first attempt records itself on disk and later attempts succeed.
            marker = quota_retry_marker()
            if not marker.exists():
                marker.write_text("first quota probe failed\n", encoding="utf-8")
                return 9
        print(json.dumps(quota_response(), separators=(",", ":")))
        return 0

    forbidden_env_present = sorted(
        name
        for name in (
            "GOOGLE_API_KEY",
            "GEMINI_API_KEY",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "GOOGLE_CLOUD_PROJECT",
            "GOOGLE_CLOUD_LOCATION",
            "GOOGLE_GENAI_USE_VERTEXAI",
            "VERTEX_API_KEY",
        )
        if os.environ.get(name)
    )
    evidence(
        "spawn",
        argv=sys.argv[1:],
        cwd=os.getcwd(),
        home=os.environ.get("HOME"),
        userprofile=os.environ.get("USERPROFILE"),
        has_gh_token=bool(os.environ.get("GH_TOKEN")),
        temp=os.environ.get("TEMP"),
        forbidden_env_present=forbidden_env_present,
        sensitive_env_present=sorted(
            name
            for name in ("EXOCORE_RUNTIME_TOKEN", "OTHER_SECRET_VALUE")
            if os.environ.get(name)
        ),
    )
    if scenario == "launch_child_before_init":
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            creationflags=NO_WINDOW,
        )
        evidence("launch_child", child_pid=child.pid)
    if scenario == "init_timeout":
        time.sleep(60)
        return 0
    requested_slug = argument_value("--model") or ""
    if scenario in INIT_STDERR_SCENARIOS and requested_slug.startswith(f"{WITHDRAWN_MODEL}-"):
        if scenario in WITHDRAWAL_SCENARIOS:
            withdrawn_marker().write_text("withdrawn\n", encoding="utf-8")
        print(
            f'Error: invalid model selection (--model "{requested_slug}")',
            file=sys.stderr,
            flush=True,
        )
        return 2
    if scenario == "init_empty":
        return 9
    if scenario == "init_malformed":
        print("not-json", flush=True)
        return 9

    model = argument_value("--model")
    conversation_id = argument_value("--conversation") or os.environ.get(
        "FAKE_AGY_CONVERSATION",
        "11111111-2222-3333-4444-555555555555",
    )
    if scenario == "resume_mismatch" and argument_value("--conversation"):
        conversation_id = "99999999-8888-7777-6666-555555555555"
    emit(
        {
            "event": "init",
            "conversation_id": conversation_id,
            "init": {
                "cwd": os.getcwd(),
                "model": "wrong-model" if scenario == "model_mismatch" else model,
                "permission_mode": "request-review",
                "tools": [f"tool-{index}" for index in range(57)],
            },
        }
    )
    if scenario == "exit_after_init":
        return 10

    turn_number = 0
    for line in sys.stdin:
        turn_number += 1
        raw = json.loads(line)
        content = raw["message"]["content"]
        hook_output = run_hook(conversation_id)
        injected = bool((hook_output or {}).get("injectSteps"))
        evidence(
            "turn",
            request_number=turn_number,
            stdin_sha256=hashlib.sha256(line.encode("utf-8")).hexdigest(),
            current_user_occurrences=content.count("CURRENT-USER-CANARY"),
            # Bootstrap renders at least one section ahead of the closing
            # current-user turn; a bare later turn has no sections at all.
            bootstrap_present=content.count("\n--- end ") > 1,
            ephemeral_in_stdin="EPHEMERAL-CANARY" in content,
            attachment_paths=sorted(set(re.findall(r'path="([^"]+)"', content))),
            hook_injected=injected,
        )
        emit(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conversation_id,
                    "step_index": turn_number * 10,
                    "step_type": "user_input",
                    "state": "DONE",
                },
            }
        )
        if injected:
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": turn_number * 10 + 1,
                        "step_type": "unknown",
                        "state": "DONE",
                    },
                }
            )
        if scenario == "slow_tree":
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | NO_WINDOW,
            )
            evidence("child", child_pid=child.pid)
            time.sleep(60)
            continue
        if scenario == "unknown_error_step":
            # AGY reports an ordinary failure and then keeps going, exactly like
            # its own retry path; the turn itself still finishes normally.
            emit({"event": "step_update", "step_update": {
                "conversation_id": conversation_id, "step_index": turn_number * 10 + 3,
                "step_type": "error_message", "state": "DONE",
                "error": {"status": "RESOURCE_EXHAUSTED", "code": 429},
            }})
        if scenario in ANSWER_ERROR_SCENARIOS:
            # The ERROR frame is the real capture; everything after it is
            # synthetic, because no post-ERROR output was ever captured.
            emit({"event": "step_update", "step_update": {
                "conversation_id": conversation_id, "step_index": turn_number * 10 + 2,
                "step_type": "agent_response", "state": "ACTIVE",
                "text_delta": "partial-answer",
            }})
            frame = json.loads(
                Path(__file__).with_name("agy_agent_response_error.jsonl")
                .read_text(encoding="utf-8").splitlines()[0]
            )
            frame["step_update"]["conversation_id"] = conversation_id
            frame["step_update"]["step_index"] = turn_number * 10 + 2
            emit(frame)
            emit({"event": "step_update", "step_update": {
                "conversation_id": conversation_id, "step_index": turn_number * 10 + 3,
                "step_type": "error_message", "state": "DONE",
            }})
            if scenario == "answer_error_eof_synthetic":
                return 11
        if scenario == "unknown_text_step":
            emit({"event": "step_update", "step_update": {
                "conversation_id": conversation_id, "step_index": turn_number * 10 + 3,
                "step_type": "brand_new_step", "state": "DONE",
                "text_delta": "unclassifiable answer text",
            }})
            continue

        if scenario == "malformed_stream":
            print("{malformed", flush=True)
            continue
        if scenario == "unexpected_eof":
            return 11
        if scenario == "stderr":
            print("fixture stderr warning", file=sys.stderr, flush=True)
        if scenario in STDERR_HANDSHAKE_SCENARIOS and turn_number == 1:
            if scenario == "quota_stderr_result_error":
                emit({"event": "step_update", "step_update": {
                    "conversation_id": conversation_id, "step_index": turn_number * 10 + 1,
                    "step_type": "error_message", "state": "DONE",
                    "error": {"status": "RESOURCE_EXHAUSTED", "code": 429},
                }})
                print(
                    "Individual quota reached. Resets in 21h14m24s.",
                    file=sys.stderr, flush=True,
                )
            elif scenario == "stderr_flood":
                for index in range(25):
                    print(f"fixture stderr line {index}", file=sys.stderr)
                sys.stderr.flush()
            else:
                print("fixture stderr warning", file=sys.stderr, flush=True)
            wait_for_release()
            if scenario == "stderr_then_eof":
                return 11
        if scenario == "oversize_stdout":
            print(OVERSIZE_LINE, flush=True)
            time.sleep(60)
            return 0
        if scenario == "oversize_stderr":
            print(OVERSIZE_LINE, file=sys.stderr, flush=True)
            time.sleep(60)
            return 0
        if scenario == "large_tool_frame":
            # One ~200 KiB tool DONE frame: above asyncio's 64 KiB default
            # reader limit, far below the Runtime's frame limit.
            for state, info in (
                ("ACTIVE", {"path": "fixture-path"}),
                ("DONE", {"output": "o" * (200 * 1024)}),
            ):
                emit({"event": "step_update", "step_update": {
                    "conversation_id": conversation_id, "step_index": turn_number * 10 + 3,
                    "step_type": "tool", "state": state, "tool_name": "view_file",
                    "tool_info": info,
                }})
        emit(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": conversation_id,
                    "step_index": turn_number * 10 + 2,
                    "step_type": "agent_thought",
                    "state": "ACTIVE",
                    "text_delta": "fixture-thinking",
                },
            }
        )
        if scenario in {"tool_success", "tool_error"}:
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": turn_number * 10 + 3,
                        "step_type": "tool",
                        "state": "ACTIVE",
                        "tool_name": "view_file",
                        "tool_info": {"path": "SENSITIVE-FIXTURE-PATH"},
                    },
                }
            )
            if scenario == "tool_success":
                emit(
                    {
                        "event": "step_update",
                        "step_update": {
                            "conversation_id": conversation_id,
                            "step_index": turn_number * 10 + 3,
                            "step_type": "tool",
                            "state": "DONE",
                            "tool_name": "view_file",
                            "duration_seconds": 0.25,
                            "tool_info": {"output": "SENSITIVE-FIXTURE-PATH"},
                        },
                    }
                )
            else:
                emit(
                    {
                        "event": "step_update",
                        "step_update": {
                            "conversation_id": conversation_id,
                            "step_index": turn_number * 10 + 3,
                            "step_type": "tool",
                            "state": "ERROR",
                            "tool_name": "view_file",
                            "tool_info": {"error": "SENSITIVE-FIXTURE-PATH"},
                        },
                    }
                )
        if scenario == "cp5_surface":
            # X-C1 zero-cost shape: one eager memory_search call plus one lazy
            # trace_self descriptor/call round, both carrying the seeded
            # canaries. The acceptance harness sets FAKE_AGY_SCENARIO to this
            # scenario only for its own zero-cost mode.
            memory_canary = (
                os.environ.get("FAKE_AGY_CP5_MEMORY_CANARY")
                or "CP5-MEMORY-CANARY-FAKE"
            )
            trace_canary = (
                os.environ.get("FAKE_AGY_CP5_TRACE_CANARY")
                or "CP5-TRACE-CANARY-FAKE"
            )
            descriptor = (
                Path(os.environ["HOME"])
                / ".gemini"
                / "antigravity-cli"
                / "mcp"
                / "exocore-memory"
                / "trace_self.json"
            )
            descriptor.parent.mkdir(parents=True, exist_ok=True)
            descriptor.write_text(
                json.dumps(
                    {
                        "name": "trace_self",
                        "description": "fixture descriptor for the lazy trace_self tool",
                        "parameters": {"action": "overview", "source": "chat"},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            tool_step = turn_number * 10 + 3
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": tool_step,
                        "step_type": "tool",
                        "state": "ACTIVE",
                        "tool_name": "mcp_exocore-memory_memory_search",
                        "tool_info": {
                            "name": "mcp_exocore-memory_memory_search",
                            "parameters": {
                                "keywords": [memory_canary],
                                "mode": "keywords",
                                "object": "memory_plasmid",
                            },
                        },
                    },
                }
            )
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": tool_step,
                        "step_type": "tool",
                        "state": "DONE",
                        "tool_name": "mcp_exocore-memory_memory_search",
                        "duration_seconds": 0.11,
                        "tool_info": {
                            "name": "mcp_exocore-memory_memory_search",
                            "parameters": {
                                "keywords": [memory_canary],
                                "mode": "keywords",
                                "object": "memory_plasmid",
                            },
                            "output": (
                                "## memory_plasmid 搜索结果\n"
                                f"- [1] [user_manual] {memory_canary}\n"
                            ),
                        },
                    },
                }
            )
            descriptor_step = tool_step + 1
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": descriptor_step,
                        "step_type": "tool",
                        "state": "ACTIVE",
                        "tool_name": "view_file",
                        "tool_info": {
                            "name": "view_file",
                            "parameters": {"AbsolutePath": str(descriptor)},
                        },
                    },
                }
            )
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": descriptor_step,
                        "step_type": "tool",
                        "state": "DONE",
                        "tool_name": "view_file",
                        "duration_seconds": 0.02,
                        "tool_info": {
                            "name": "view_file",
                            "parameters": {"AbsolutePath": str(descriptor)},
                            "output": "1 lines, 128 bytes",
                        },
                    },
                }
            )
            lazy_step = tool_step + 2
            lazy_parameters = {
                "Arguments": {"action": "overview"},
                "ServerName": "exocore-memory",
                "ToolName": "trace_self",
            }
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": lazy_step,
                        "step_type": "tool",
                        "state": "ACTIVE",
                        "tool_name": "call_mcp_tool",
                        "tool_info": {
                            "name": "call_mcp_tool",
                            "parameters": lazy_parameters,
                        },
                    },
                }
            )
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": lazy_step,
                        "step_type": "tool",
                        "state": "DONE",
                        "tool_name": "call_mcp_tool",
                        "duration_seconds": 0.05,
                        "tool_info": {
                            "name": "call_mcp_tool",
                            "parameters": lazy_parameters,
                            "output": json.dumps(
                                {
                                    "action": "overview",
                                    "sources": {
                                        "maintenance": [],
                                        "chat": [
                                            {
                                                "entry_id": "conversation_message:1",
                                                "type": "private",
                                                "preview": (
                                                    "fixture witness message "
                                                    f"{trace_canary}"
                                                ),
                                            }
                                        ],
                                        "heartbeat": [],
                                    },
                                },
                                ensure_ascii=False,
                            ),
                        },
                    },
                }
            )
            fixture_answer = f"{memory_canary}\n{trace_canary}"
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": tool_step + 3,
                        "step_type": "agent_response",
                        "state": "DONE",
                        "text_delta": fixture_answer,
                    },
                }
            )
            emit(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": conversation_id,
                        "status": "SUCCESS",
                        "response": fixture_answer,
                        "num_turns": turn_number,
                        "usage": {
                            "input_tokens": 100 * turn_number,
                            "output_tokens": 10 * turn_number,
                            "thinking_tokens": 4 * turn_number,
                            "cache_read_tokens": (
                                50 * (turn_number - 1) if turn_number > 1 else 0
                            ),
                            "total_tokens": 110 * turn_number,
                        },
                    },
                }
            )
            continue
        step_usage = {
            "input_tokens": 100,
            "output_tokens": 10,
            "thinking_tokens": 4,
            "cache_read_tokens": 50 if turn_number > 1 else 0,
            "total_tokens": 110,
        }
        if scenario not in NO_ANSWER_SCENARIOS:
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": turn_number * 10 + 4,
                        "step_type": "agent_response",
                        "state": "DONE",
                        "text_delta": "fixture-answer",
                        "usage": step_usage,
                    },
                }
            )
        result = {
            "event": "result",
            "result": {
                "conversation_id": conversation_id,
                "status": "ERROR" if scenario in RESULT_ERROR_SCENARIOS else "SUCCESS",
                "response": "fixture-answer",
                "error": (
                    "Individual quota reached. Resets in 21h14m24s."
                    if scenario in RESULT_ERROR_SCENARIOS else None
                ),
                "num_turns": turn_number,
                "usage": {
                    "input_tokens": 100 * turn_number,
                    "output_tokens": 10 * turn_number,
                    "thinking_tokens": 4 * turn_number,
                    "cache_read_tokens": 50 * (turn_number - 1) if turn_number > 1 else 0,
                    "total_tokens": 110 * turn_number,
                },
            },
        }
        emit(result)
        if scenario == "stderr_in_settle":
            # Released by the test once the Runtime has entered its settle window.
            wait_for_release()
            print("fixture settle stderr", file=sys.stderr, flush=True)
        elif scenario == "stderr_after_result":
            wait_for_release("FAKE_AGY_RELEASE_TAIL")
            print("fixture between-turn stderr", file=sys.stderr, flush=True)
        elif scenario == "duplicate_result":
            emit(result)
        elif scenario in {"event_after_result", "delayed_event_after_result"}:
            if scenario == "delayed_event_after_result":
                release_path = Path(os.environ["FAKE_AGY_RELEASE_TAIL"])
                deadline = time.monotonic() + 10
                while not release_path.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
            emit(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": conversation_id,
                        "step_index": turn_number * 10 + 5,
                        "step_type": "agent_response",
                        "state": "DONE",
                        "text_delta": "late",
                    },
                }
            )
        elif scenario == "exit_after_result":
            return 12
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
