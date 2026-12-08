"""Deterministic Pi requested-to-effective execution policy (Issue #153)."""

from __future__ import annotations

from exocore_runtime.contracts import (
    EffectiveResolution,
    EffortLevel,
    ProcessExecutionOptions,
)
from exocore_runtime.errors import ProviderAdapterError


RESOLVER_POLICY_REVISION = "pi-scoped-v1"
SECURITY_POLICY_REVISION = "pi-tool-perm-v1"
LAUNCH_ENVIRONMENT_REVISION = "pi-isolated-env-v1"

_EFFORT_BY_THINKING_LEVEL: dict[str, EffortLevel] = {
    "off": "off",
    "low": "low",
    "medium": "medium",
    "auto": "medium",
    "high": "high",
    "max": "xhigh",
}
_DEFAULT_EFFORT: EffortLevel = "medium"


def parse_pi_model_slug(slug: str) -> tuple[str, str]:
    """Split an exact Pi ``<provider>/<model_id>`` slug on the first ``/``.

    Supports nested provider model IDs such as
    ``commandcode/deepseek/deepseek-v4.1-flash`` ->
    ``("commandcode", "deepseek/deepseek-v4.1-flash")``.
    """

    if not isinstance(slug, str) or "/" not in slug:
        raise ProviderAdapterError("unsupported_requested_execution", status_code=422)
    if any(ch.isspace() or ord(ch) < 32 or ch == "\x7f" for ch in slug):
        raise ProviderAdapterError("unsupported_requested_execution", status_code=422)
    provider, model_id = slug.split("/", 1)
    if not provider or not model_id or model_id.startswith("/"):
        raise ProviderAdapterError("unsupported_requested_execution", status_code=422)
    return provider, model_id


def resolve_execution(
    requested_model_id: str,
    requested_thinking_level: str,
    provider_model_slug: str | None = None,
) -> EffectiveResolution:
    """Resolve one Pi turn's provider/model slug and thinking level."""

    raw_slug = provider_model_slug if provider_model_slug is not None else requested_model_id
    provider, model_id = parse_pi_model_slug(raw_slug)
    normalized_slug = f"{provider}/{model_id}"
    effort = _EFFORT_BY_THINKING_LEVEL.get(requested_thinking_level, _DEFAULT_EFFORT)
    options = ProcessExecutionOptions(
        provider_model_slug=normalized_slug,
        effort=effort,
        sandbox=True,
        security_policy_revision=SECURITY_POLICY_REVISION,
        launch_environment_revision=LAUNCH_ENVIRONMENT_REVISION,
    )
    return EffectiveResolution(
        provider_model_slug=normalized_slug,
        effort=effort,
        resolver_policy_revision=RESOLVER_POLICY_REVISION,
        process_options=options,
    )
