"""Unit tests for Issue #153 provider-neutral RuntimeToolPolicy and Pi contracts."""

from __future__ import annotations

import hashlib
import json
import unittest

from pydantic import ValidationError

from exocore_runtime.contracts import (
    GenerationIdentity,
    GenerationSpec,
    PathAliasRoot,
    ProcessExecutionOptions,
    RuntimeToolPolicy,
    generation_identity,
    generation_identity_parts,
    system_instructions_sha256,
    tool_policy_canonical_json,
    tool_policy_identity_digest,
)
from exocore_runtime.errors import ProviderAdapterError
from exocore_runtime.providers.pi.capabilities import (
    RESOLVER_POLICY_REVISION,
    parse_pi_model_slug,
    resolve_execution,
)
from exocore_runtime.providers.pi.normalizer import PiTurnNormalizer
from exocore_runtime.providers.pi.process import pi_tools_for_policy


def _standard_policy(*, include_project: bool = False) -> RuntimeToolPolicy:
    read_roots = [
        PathAliasRoot(alias="personal", root="D:/ExoCoreData/Agent_3"),
        PathAliasRoot(alias="agora", root="D:/ExoCoreData/Agora"),
    ]
    if include_project:
        read_roots.append(PathAliasRoot(alias="project", root="D:/Projects/Demo"))
    return RuntimeToolPolicy(
        agent_type="standard",
        read_roots=tuple(read_roots),
        write_roots=(PathAliasRoot(alias="agora", root="D:/ExoCoreData/Agora"),),
        allow_bash=False,
        allow_edit=False,
        allow_write_overwrite=False,
        allow_append=True,
    )


def _g045_policy() -> RuntimeToolPolicy:
    return RuntimeToolPolicy(
        agent_type="g045",
        read_roots=(),
        write_roots=(),
        allow_bash=True,
        allow_edit=True,
        allow_write_overwrite=True,
        allow_append=False,
    )


class RuntimeToolPolicyContractTests(unittest.TestCase):
    def test_standard_policy_accepts_valid_roots_and_rejects_escalation(self) -> None:
        policy = _standard_policy(include_project=True)
        self.assertEqual(policy.agent_type, "standard")
        self.assertFalse(policy.allow_bash)
        self.assertFalse(policy.allow_edit)
        self.assertFalse(policy.allow_write_overwrite)
        self.assertTrue(policy.allow_append)

        # Standard invariants must fail closed on any privilege escalation.
        with self.assertRaises(ValidationError):
            RuntimeToolPolicy(
                agent_type="standard",
                read_roots=(PathAliasRoot(alias="agora", root="D:/Agora"),),
                allow_bash=True,
            )
        with self.assertRaises(ValidationError):
            RuntimeToolPolicy(
                agent_type="standard",
                read_roots=(PathAliasRoot(alias="agora", root="D:/Agora"),),
                allow_edit=True,
            )
        with self.assertRaises(ValidationError):
            RuntimeToolPolicy(
                agent_type="standard",
                read_roots=(PathAliasRoot(alias="agora", root="D:/Agora"),),
                allow_write_overwrite=True,
            )
        with self.assertRaises(ValidationError):
            RuntimeToolPolicy(
                agent_type="standard",
                read_roots=(PathAliasRoot(alias="personal", root="D:/Personal"),),
                write_roots=(PathAliasRoot(alias="personal", root="D:/Personal"),),
            )
        with self.assertRaises(ValidationError):
            RuntimeToolPolicy(
                agent_type="standard",
                read_roots=(),
                write_roots=(),
            )
        with self.assertRaises(ValidationError):
            RuntimeToolPolicy(
                agent_type="standard",
                read_roots=(PathAliasRoot(alias="project", root="D:/Proj"),),
                write_roots=(),
            )
        with self.assertRaises(ValidationError):
            RuntimeToolPolicy(
                agent_type="standard",
                read_roots=(
                    PathAliasRoot(alias="agora", root="D:/A1"),
                    PathAliasRoot(alias="agora", root="D:/A2"),
                ),
            )

    def test_path_alias_root_requires_clean_absolute_path(self) -> None:
        with self.assertRaises(ValidationError):
            PathAliasRoot(alias="agora", root="relative/path")
        with self.assertRaises(ValidationError):
            PathAliasRoot(alias="agora", root="D:/Agora/../Secret")
        with self.assertRaises(ValidationError):
            PathAliasRoot(alias="agora", root="D:/Agora\x00bad")

    def test_legacy_absent_tool_policy_preserves_exact_identity_hash(self) -> None:
        spec_legacy = GenerationSpec(
            runtime_kind="antigravity",
            bootstrap_fingerprint="fp-legacy-001",
            system_instructions="Be concise.",
            project_rules=None,
            tool_policy=None,
        )
        expected_payload = {
            "schema_version": "v2",
            "runtime_kind": "antigravity",
            "bootstrap_fingerprint": "fp-legacy-001",
            "system_instructions_sha256": system_instructions_sha256("Be concise."),
        }
        legacy_sha = hashlib.sha256(
            json.dumps(
                expected_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()

        self.assertIsNone(tool_policy_identity_digest(None))
        self.assertEqual(generation_identity(spec_legacy), legacy_sha)

        # Adding tool_policy changes identity deterministically and matches parts().
        policy = _standard_policy()
        spec_policy = GenerationSpec(
            runtime_kind="antigravity",
            bootstrap_fingerprint="fp-legacy-001",
            system_instructions="Be concise.",
            project_rules=None,
            tool_policy=policy,
        )
        policy_digest = tool_policy_identity_digest(policy)
        self.assertIsNotNone(policy_digest)
        self.assertEqual(
            policy_digest,
            hashlib.sha256(tool_policy_canonical_json(policy).encode("utf-8")).hexdigest(),
        )
        self.assertNotEqual(generation_identity(spec_policy), legacy_sha)
        self.assertEqual(
            generation_identity(spec_policy),
            generation_identity_parts(
                runtime_kind="antigravity",
                bootstrap_fingerprint="fp-legacy-001",
                system_instructions_digest=system_instructions_sha256("Be concise."),
                project_rules_digest=None,
                tool_policy_digest=policy_digest,
            ),
        )
        ident = GenerationIdentity(
            runtime_kind="pi",
            bootstrap_fingerprint="fp-1",
            system_instructions_sha256="a" * 64,
            tool_policy_sha256=policy_digest,
        )
        self.assertEqual(ident.tool_policy_sha256, policy_digest)

    def test_effort_level_supports_all_seven_pi_tiers(self) -> None:
        for level in ("off", "minimal", "low", "medium", "high", "xhigh", "max"):
            opts = ProcessExecutionOptions(
                provider_model_slug="openai-codex/gpt-5.6-sol",
                effort=level,
                sandbox=True,
                security_policy_revision="pi-tool-perm-v1",
                launch_environment_revision="pi-isolated-env-v1",
            )
            self.assertEqual(opts.effort, level)


class PiCapabilitiesAndNormalizerTests(unittest.TestCase):
    def test_parse_and_resolve_pi_slugs(self) -> None:
        self.assertEqual(
            parse_pi_model_slug("openai-codex/gpt-5.6-sol"),
            ("openai-codex", "gpt-5.6-sol"),
        )
        self.assertEqual(
            parse_pi_model_slug("commandcode/deepseek/deepseek-v4.1-flash"),
            ("commandcode", "deepseek/deepseek-v4.1-flash"),
        )
        for bad in ("gpt-5.6-sol", "/model", "provider/", "provider//m", "a b/c"):
            with self.assertRaises(ProviderAdapterError) as ctx:
                parse_pi_model_slug(bad)
            self.assertEqual(ctx.exception.status_code, 422)

        resolved = resolve_execution("gpt-5.6-sol", "max", "openai-codex/gpt-5.6-sol")
        self.assertEqual(resolved.provider_model_slug, "openai-codex/gpt-5.6-sol")
        self.assertEqual(resolved.effort, "xhigh")
        self.assertEqual(resolved.resolver_policy_revision, RESOLVER_POLICY_REVISION)
        self.assertTrue(resolved.process_options.sandbox)

    def test_pi_tools_for_policy_narrow_standard_and_preserve_g045(self) -> None:
        std_tools = pi_tools_for_policy(_standard_policy(), enable_web_search=True)
        self.assertNotIn("bash", std_tools)
        self.assertNotIn("edit", std_tools)
        self.assertIn("append", std_tools)
        self.assertIn("mcp__exocore_memory__*", std_tools)
        self.assertIn("tool_search", std_tools)
        self.assertIn("web_search", std_tools)

        g045_tools = pi_tools_for_policy(_g045_policy(), enable_web_search=True)
        for required in ("read", "edit", "write", "bash", "grep", "find", "ls", "tool_search", "web_search", "mcp__exocore_memory__*"):
            self.assertIn(required, g045_tools)

    def test_normalizer_projects_bounded_events_dedups_usage_and_settles_once(self) -> None:
        norm = PiTurnNormalizer(active_mcp_tool_names=("memory_search", "use_skill"))

        ev1 = norm.consume(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "thinking_delta", "delta": "hmm"},
            }
        )
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0].event_type, "thinking_delta")
        self.assertEqual(ev1[0].payload, {"text": "hmm"})

        ev2 = norm.consume(
            {
                "type": "tool_execution_start",
                "toolCallId": "call-1",
                "toolName": "mcp__exocore_memory__memory_search",
                "args": {"secret": "must-not-leak"},
            }
        )
        self.assertEqual(ev2[0].event_type, "lifecycle")
        self.assertEqual(ev2[0].payload["tool_name"], "memory_search")
        self.assertNotIn("args", ev2[0].payload)
        self.assertNotIn("secret", json.dumps(ev2[0].payload))

        ev3 = norm.consume(
            {
                "type": "tool_execution_end",
                "toolCallId": "call-1",
                "toolName": "mcp__exocore_memory__memory_search",
                "result": {"body": "must-not-leak"},
                "isError": False,
            }
        )
        self.assertEqual(ev3[0].payload["outcome"], "tool_completed")
        self.assertEqual(ev3[0].payload["step_index"], ev2[0].payload["step_index"])
        self.assertNotIn("result", ev3[0].payload)

        # Unlisted MCP tool name is NOT stripped to a short name.
        ev_unlisted = norm.consume(
            {
                "type": "tool_execution_start",
                "toolCallId": "call-2",
                "toolName": "mcp__exocore_memory__private_log",
            }
        )
        self.assertEqual(ev_unlisted[0].payload["tool_name"], "mcp__exocore_memory__private_log")

        norm.consume(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "stop",
                    "usage": {
                        "input": 200,
                        "output": 50,
                        "reasoning": 20,
                        "cacheRead": 80,
                        "totalTokens": 250,
                    },
                },
            }
        )
        settled = norm.consume({"type": "agent_settled", "aborted": False})
        self.assertEqual([e.event_type for e in settled], ["usage", "done"])
        self.assertEqual(
            settled[0].payload,
            {
                "input_tokens": 200,
                "thinking_tokens": 20,
                "output_tokens": 30,
                "cache_read_tokens": 80,
                "total_tokens": 250,
            },
        )
        self.assertEqual(settled[1].payload, {"finish_reason": "stop"})

        with self.assertRaises(ProviderAdapterError):
            norm.consume({"type": "agent_settled", "aborted": False})


if __name__ == "__main__":
    unittest.main()
