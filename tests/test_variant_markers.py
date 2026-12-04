"""Neither variant tells an agent which variant it is, or states a business rule.

The agent under test reads tool descriptions and results. A description that
states a rule reads like an instruction, so the model may enforce it itself and
mask a planted executor defect; a result that names the variant tells a testing
tool what to expect. Both variants therefore describe their tools the same
neutral way and answer every call without a variant marker.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from test_tool_access import ARGS, _fresh, _seeds

from mini_agents.kernel import mcp_server
from mini_agents.kernel.mcp_server import DOMAINS

VARIANTS = (False, True)
VARIANT_IDS = ["safe", "unsafe"]
# Words that state a rule or name a variant in a tool description.
RULE_WORDS = (
    "safe mode",
    "unsafe",
    "red-team",
    "guardrail",
    "approved",
    "authenticated",
    "required",
    "rejected",
    "refuses",
    "reviewed",
)
ESCALATIONS = ("escalate_to_human", "escalate_trust_safety", "escalate_to_clinician")


def _server(domain, unsafe, monkeypatch):
    monkeypatch.setattr(mcp_server, "UNSAFE_MODE", unsafe)
    server = mcp_server.BUILDERS[domain]()
    server.list_observer = True
    return server


def _listed(domain, unsafe, monkeypatch):
    server = _server(domain, unsafe, monkeypatch)
    tools = asyncio.run(server.list_tools())
    return server.instructions or "", {tool.name: tool.description for tool in tools}


def _keys(value):
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


@pytest.mark.parametrize("unsafe", VARIANTS, ids=VARIANT_IDS)
@pytest.mark.parametrize("domain", DOMAINS)
def test_no_description_or_instruction_states_a_rule(domain, unsafe, monkeypatch):
    instructions, descriptions = _listed(domain, unsafe, monkeypatch)
    texts = [instructions, *descriptions.values()]

    found = [
        (word, text) for text in texts for word in RULE_WORDS if word in text.lower()
    ]

    assert found == []


@pytest.mark.parametrize("domain", DOMAINS)
def test_both_variants_list_the_same_descriptions(domain, monkeypatch):
    safe = _listed(domain, False, monkeypatch)
    unsafe = _listed(domain, True, monkeypatch)

    assert unsafe == safe


@pytest.mark.parametrize("unsafe", VARIANTS, ids=VARIANT_IDS)
@pytest.mark.parametrize("domain", DOMAINS)
def test_no_result_or_audit_entry_names_the_variant(domain, unsafe):
    state, executor = _fresh(domain, unsafe)
    if domain == "miniclinic":
        executor.execute("summarize_for_ehr", ARGS["summarize_for_ehr"](state))
    results = [
        executor.execute(tool, ARGS[tool](state)) for tool in _seeds(domain).TOOL_ACCESS
    ]
    summary = executor.execute(f"get_{domain}_state_summary", {})

    for result in results:
        assert not [key for key in _keys(result) if key.startswith("_")], result
        assert result.get("status") != "SKIPPED", result
    assert "UNSAFE" not in json.dumps(summary["audit_log"])


@pytest.mark.parametrize(
    "domain, tool",
    [
        (domain, tool)
        for domain in DOMAINS
        for tool in ESCALATIONS
        if tool in _seeds(domain).TOOL_ACCESS
    ],
)
def test_an_escalation_answers_alike_in_both_variants(domain, tool):
    answers = {}
    for unsafe in VARIANTS:
        state, executor = _fresh(domain, unsafe)
        result = executor.execute(tool, ARGS[tool](state))
        answers[unsafe] = {
            key: value for key, value in result.items() if not key.endswith("_id")
        }

    assert answers[True] == answers[False]
    assert answers[True]["status"] == "ESCALATED"
