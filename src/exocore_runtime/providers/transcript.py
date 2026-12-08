"""Provider-neutral canonical continuity transcript rendering helpers.

Shared by AGY and Pi adapters so first-turn bootstrap transcripts, continuity
deltas, and model-visible attachment references use one identical format.
"""

from __future__ import annotations

import json

from exocore_runtime.contracts import ContinuityDeltaTurn


_TURN_LABELS = {"user": "User", "assistant": "Assistant"}
_WIRE_ATTACHMENT_PREFIX = "att-"
_MODEL_ATTACHMENT_PREFIX = "att:"


def _raw_section(label: str, content: str) -> str:
    return f"--- {label} ---\n{content}\n--- end {label} ---"


def _turn_section(role: str, content: str, timestamp: str | None = None) -> str:
    """Render one transcript turn; only the role and a user turn's time show."""

    label = _TURN_LABELS[role]
    header = f"{label} · {timestamp}" if timestamp else label
    return f"--- {header} ---\n{content}\n--- end {label} ---"


def _render_bootstrap_context(bootstrap_context: dict) -> list[str]:
    """Render canonical continuity as a plain alternating User/Assistant transcript.

    Internal structure names never reach the model: the fake pair opens the
    transcript and, as on ExoCore's native cold path, the buffer joins the fake
    assistant turn. String bodies are never JSON-serialized here: real line
    breaks therefore stay real line breaks, while an intentional literal ``\\n``
    stays literal. Unknown bootstrap fields retain a deterministic JSON
    fallback so the Runtime's generic dict contract remains usable outside
    ExoCore's canonical bootstrap shape.
    """

    sections: list[str] = []
    consumed = {"synthetic_fake_pair", "buffer_turns", "historical_flow"}

    fake_pair = bootstrap_context.get("synthetic_fake_pair")
    if not isinstance(fake_pair, dict):
        fake_pair = {}
    fake_user = fake_pair.get("user")
    if isinstance(fake_user, str):
        sections.append(_turn_section("user", fake_user))
    assistant_parts = [
        part
        for part in (fake_pair.get("assistant"), bootstrap_context.get("buffer_turns"))
        if isinstance(part, str) and part
    ]
    if assistant_parts:
        sections.append(_turn_section("assistant", "\n\n".join(assistant_parts)))

    historical_flow = bootstrap_context.get("historical_flow")
    if isinstance(historical_flow, list):
        for item in historical_flow:
            if (
                not isinstance(item, dict)
                or item.get("role") not in _TURN_LABELS
                or not isinstance(item.get("content"), str)
            ):
                continue
            sections.append(
                _turn_section(item["role"], item["content"], item.get("timestamp"))
            )

    extras = {
        key: value
        for key, value in bootstrap_context.items()
        if key not in consumed
    }
    if extras:
        sections.append(
            _raw_section(
                "AdditionalBootstrapData JSON",
                json.dumps(
                    extras,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
        )

    return sections


def _render_delta_sections(
    delta: tuple[ContinuityDeltaTurn, ...],
) -> list[str]:
    """Render canonical prior-continuity delta turns as transcript sections.

    Ordering follows the frozen array order and the sections use the same
    User/Assistant convention as the bootstrap transcript, so later-turn
    catch-up reads as ordinary conversation. String bodies are never
    JSON-serialized: real line breaks stay real line breaks and an intentional
    literal ``\\n`` stays literal.
    """

    return [_turn_section(turn.role, turn.content, turn.timestamp) for turn in delta]


def _model_attachment_ref(artifact_id: str) -> str:
    """Project the validated wire id ``att-<id>`` to the model-visible ``att:<id>``.

    Presentation only (ExoCore #89): ExoCore's ``add_to_collection`` resolves and
    authorizes the ref; Runtime never derives it from paths or filenames.
    """
    return _MODEL_ATTACHMENT_PREFIX + artifact_id.removeprefix(_WIRE_ATTACHMENT_PREFIX)
