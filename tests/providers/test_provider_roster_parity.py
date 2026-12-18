"""Provider roster parity against the Hermes snapshot."""

from __future__ import annotations

import unittest

from harness_core.providers.cloud_provider import CloudProviderType
from harness_core.providers.registry import PROVIDER_SPECS, get_provider_spec

# Every unique provider id extracted from benchmarks/hermes-agent/plugins/model-providers.
HERMES_PROVIDER_IDS = (
    "actual",
    "ai-gateway",
    "alibaba",
    "alibaba-cn",
    "alibaba-coding-plan",
    "alibaba-coding-plan-cn",
    "alibaba-token-plan",
    "alibaba-token-plan-cn",
    "anthropic",
    "arcee",
    "azure-foundry",
    "bedrock",
    "commandcode",
    "commandcode-anthropic",
    "custom",
    "deepinfra",
    "deepseek",
    "fireworks",
    "gemini",
    "gmi",
    "huggingface",
    "kilocode",
    "kimi-coding",
    "lmstudio",
    "meta-ai",
    "minimax",
    "minimax-cn",
    "minimax-oauth",
    "nebius-token-factory",
    "nous",
    "novita",
    "nvidia",
    "ollama-cloud",
    "openai-codex",
    "opencode-go",
    "opencode-zen",
    "openrouter",
    "qwen-oauth",
    "router",
    "solstice",
    "stepfun",
    "tencent-tokenhub",
    "upstage",
    "vertex",
    "xai",
    "xiaomi",
    "zai",
)


class TestProviderRosterParity(unittest.TestCase):
    def test_every_hermes_provider_resolves(self) -> None:
        """Each Hermes provider id has a HEX counterpart (directly or by alias)."""
        missing = [pid for pid in HERMES_PROVIDER_IDS if get_provider_spec(pid) is None]
        self.assertEqual(missing, [])

    def test_specs_and_cloud_provider_types_agree(self) -> None:
        """The metadata catalog and the routable enum cannot drift apart."""
        spec_ids = {spec.id for spec in PROVIDER_SPECS}
        enum_ids = {member.value for member in CloudProviderType}
        self.assertEqual(spec_ids - enum_ids, set())
        self.assertEqual(enum_ids - spec_ids, set())

    def test_catalog_has_unique_ids(self) -> None:
        ids = [spec.id for spec in PROVIDER_SPECS]
        self.assertEqual(len(ids), len(set(ids)))
