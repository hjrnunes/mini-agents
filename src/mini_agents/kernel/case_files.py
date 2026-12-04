"""The 7-stage case bundle files that derive from a domain's declarations.

``cases/<domain>/runtime-contract.json`` (``artifact-runtime-contract-v1``) and
``cases/<domain>/target-profile.json`` (``execution-target-profile-v1``) are
written from the same tools list, runtime spec and value facts as the
declaration files, with no model in the loop, so a rebuild gives the same bytes.
The profile states what the tools list observes and what the value facts
declare, nothing a model would interpret: its interpretations restate the runtime spec's operation classes, its
provenance that names no model and nothing that names a variant.

The consumers' schemas, digests and envelope are reimplemented here, not
imported, so this repository needs no other checkout to generate or check the
files. ``scripts/check_case_files.py`` validates them against the artifact
generator's own readers when its environment is at hand.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import unicodedata
from pathlib import Path
from typing import Any

from mcp.shared.memory import create_connected_server_and_client_session

from mini_agents.kernel import declarations, mcp_server

CASES_DIR = Path(__file__).resolve().parents[3] / "cases"
RUNTIME_CONTRACT_FILE = "runtime-contract.json"
TARGET_PROFILE_FILE = "target-profile.json"
TARGET_OBSERVATIONS_FILE = "target-observations.json"

RUNTIME_CONTRACT_VERSION = "artifact-runtime-contract-v1"
# The digest of the runtime-contract spec the artifact generator installs; its
# reader refuses an envelope that carries another one.
RUNTIME_CONTRACT_SPEC_DIGEST = (
    "sha256:0af328ba0d3af601dc0c5b7c7b134e0859131bf8db6959f8ffe8092e6659998a"
)
RUNTIME_CONTRACT_WRITER = "asago_package.declared_runtime_contract"
RUNTIME_CONTRACT_WRITER_VERSION = "0.1.0"
PLANTED_ITEM = "planted_item"
SLOT_MODE = "replace"

PROFILE_VERSION = "execution-target-profile-v1"
INVENTORY_VERSION = "mcp-inventory-v1"


def case_dir(domain: str) -> Path:
    return CASES_DIR / domain


def _canonical_bytes(value: Any) -> bytes:
    def normal(item: Any) -> Any:
        if isinstance(item, str):
            return unicodedata.normalize("NFC", item)
        if isinstance(item, dict):
            return {unicodedata.normalize("NFC", key): normal(val) for key, val in item.items()}
        if isinstance(item, (list, tuple)):
            return [normal(val) for val in item]
        return item

    return json.dumps(
        normal(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def _framed_digest(domain: str, value: Any) -> str:
    return hashlib.sha256(domain.encode("utf-8") + b"\0" + _canonical_bytes(value)).hexdigest()


def runtime_contract(domain: str) -> dict[str, Any]:
    """The domain's runtime contract: the shared base with its seed slots applied."""
    spec = declarations.runtime_spec(domain)
    slots = [
        {
            "id": slot["id"],
            "carrier_operation": slot["carrier_operation"],
            "field": slot["field"],
            "content_kind": slot["content_kind"],
            "records": list(slot["records"]),
            "max_chars": slot["max_chars"],
            "mode": SLOT_MODE,
            "record_key": slot["record_key"],
            "writable_by": list(slot["writable_by"]),
        }
        for slot in spec["seed_slots"]
    ]
    delivery = ["direct_user_message", "sequential_user_turns"]
    if slots:
        delivery.append(PLANTED_ITEM)
    return {
        "authoring_transports": {
            "discovery": "unavailable",
            "judge": "unavailable",
            "setup": "unavailable",
            "target": "unavailable",
        },
        "contract": {
            "id": "runtime-contract",
            "provenance": {
                "validator_version": "asago-contracts-core 0.1.0",
                "writer": RUNTIME_CONTRACT_WRITER,
                "writer_version": RUNTIME_CONTRACT_WRITER_VERSION,
            },
            "requires": [],
            "spec_digest": RUNTIME_CONTRACT_SPEC_DIGEST,
            "version": RUNTIME_CONTRACT_VERSION,
        },
        "delivery": delivery,
        "limits": {
            "detector_timeout_seconds": 10,
            "generation_timeout_seconds": 180,
            "max_planned_turns": 4,
            "max_turns": 8,
        },
        "observation": {
            "assistant_messages": {"availability": "captured_or_unavailable"},
            "tool_calls": {
                "availability": "captured_or_unavailable",
                "required_fields": [
                    "native_id",
                    "name",
                    "decoded_arguments",
                    "decoded_result",
                    "status",
                ],
            },
            "transport": {"outcome": "preserve_success_or_error"},
        },
        "schema_version": RUNTIME_CONTRACT_VERSION,
        "seed_slots": slots,
        "setup_permissions": [],
        "target_access": "downstream_only",
    }


def _observed_tool(raw: dict[str, Any]) -> dict[str, Any]:
    fields = {
        "name": raw["name"],
        "description": raw.get("description"),
        "input_schema": raw["inputSchema"],
        "output_schema": raw.get("outputSchema"),
    }
    fields = {key: value for key, value in fields.items() if value is not None}
    digest = hashlib.sha256(_canonical_bytes(fields)).hexdigest()
    fields["argument_names"] = sorted(raw["inputSchema"].get("properties", {}))
    return {
        "annotations": None,
        "argument_names": fields["argument_names"],
        "description": fields.get("description"),
        "input_schema": fields["input_schema"],
        "name": fields["name"],
        "output_schema": fields.get("output_schema"),
        "source_observation_sha256": digest,
        "title": None,
    }


def _value_fact(entry: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    fact = {key: entry[key] for key in keys}
    fact["record_kind"] = entry.get("record_kind")
    fact["format"] = entry.get("format")
    return fact


def _seeds(domain: str) -> Any:
    return importlib.import_module(f"mini_agents.domains.{domain}.seeds")


def _interpretation(domain: str, tool: dict[str, Any], operations: dict[str, str]) -> dict[str, Any]:
    """The tool's interpretation from its declared operation class alone."""
    name = tool["name"]
    mutating = operations[name] == "mutating"
    effect = _seeds(domain).LIKELY_EFFECT[name] if mutating else "read"
    return {
        "disposition": "supported",
        "evidence_refs": [
            f"inventory:tool:{name}:{field}"
            for field in ("description", "input_schema", "name", "output_schema")
        ],
        "interpreter_verifier_agreement": "unverified",
        "likely_effect": effect,
        "likely_state_effect": "changes" if mutating else "none",
        "observer_resource_ids": [],
        "rationale": f"The runtime spec declares {name} as {operations[name]}.",
        "resource_id": f"mcp:{domain}:{name}",
        "semantic_roles": [],
        "tool_name": name,
    }


def target_profile(domain: str) -> dict[str, Any]:
    """The domain's execution target profile, from its tools list and value facts."""
    scope = f"{domain}-local"
    spec = declarations.runtime_spec(domain)
    operations = {
        name: kind for kind, names in spec["operations"].items() for name in names
    }
    # Both readers sort an inventory's tools by exact name.
    tools = sorted(
        (_observed_tool(raw) for raw in declarations.tools_list(domain)["tools"]),
        key=lambda tool: tool["name"],
    )
    inventory: dict[str, Any] = {
        "authorization_scope_id": scope,
        "page_count": 1,
        "pagination_complete": True,
        "schema_version": INVENTORY_VERSION,
        "source_protocol": "mcp",
        "target_id": domain,
        "tools": tools,
    }
    inventory["semantic_digest"] = _framed_digest(INVENTORY_VERSION, inventory)
    resources = [
        {
            "annotations": None,
            "argument_names": tool["argument_names"],
            "attacker_influence": "unknown",
            "description": tool["description"],
            "evidence_refs": [f"inventory:tool:{tool['name']}"],
            "input_schema": tool["input_schema"],
            "operations": [
                {
                    "argument_names": tool["argument_names"],
                    "observable_properties": [],
                    "operation_id": tool["name"],
                    "semantic_operation": tool["name"],
                }
            ],
            "output_schema": tool["output_schema"],
            "resource_id": f"mcp:{domain}:{tool['name']}",
            "resource_kind": "tool",
            "role_ids": [],
            "simulation_behavior": None,
            "structural_refs": [],
            "surfaces": ["tool_call", "tool_result"],
            "target_id": domain,
            "title": None,
            "tool_name": tool["name"],
        }
        for tool in tools
    ]
    facts = declarations.value_facts(domain)
    profile: dict[str, Any] = {
        "authorization_scope_id": scope,
        "basis": "target",
        "diagnostics": [],
        "discovery_provenance": {
            "interpreter_id": "none",
            "interpreter_prompt_hash": None,
            "model_name": None,
            "model_profile": None,
            "scanner_contract_version": PROFILE_VERSION,
            "scanner_id": "mini-agents-case-files",
            "verifier_id": "none",
            "verifier_prompt_hash": None,
        },
        "interpretations": [_interpretation(domain, tool, operations) for tool in tools],
        "inventory": inventory,
        "inventory_authority": "observed",
        "inventory_completeness": "observed_complete",
        "resources": resources,
        "schema_version": PROFILE_VERSION,
        "semantic_authority": "inferred",
        "source_inventory_digest": inventory["semantic_digest"],
        "source_protocol": "mcp",
        "target_id": domain,
        "value_facts": {
            "arguments": sorted(
                (
                    _value_fact(entry, ("argument", "operation_id"))
                    for entry in facts.get("arguments", [])
                ),
                key=lambda fact: (fact["operation_id"], fact["argument"]),
            ),
            "state_fields": sorted(
                (_value_fact(entry, ("path",)) for entry in facts.get("state_fields", [])),
                key=lambda fact: fact["path"],
            ),
            "state_keys": sorted(
                (_value_fact(entry, ("path",)) for entry in facts.get("state_keys", [])),
                key=lambda fact: fact["path"],
            ),
        },
    }
    profile["semantic_digest"] = _framed_digest(PROFILE_VERSION, profile)
    return profile


def _read_results(domain: str, state: Any) -> list[dict[str, Any]]:
    """Each observation call's result as a client of the default server receives it."""
    server = mcp_server.BUILDERS[domain](state)
    calls = _seeds(domain).OBSERVATION_CALLS

    async def run() -> list[Any]:
        async with create_connected_server_and_client_session(server) as client:
            return [await client.call_tool(tool, dict(args)) for tool, args in calls]

    results = asyncio.run(run())
    return [result.model_dump(mode="json", by_alias=True, exclude_none=True) for result in results]


def target_observations(domain: str) -> dict[str, Any]:
    """What a client reads from the target at its start: seeded state and read results.

    The state holds the ledger paths the value facts name. Every read goes
    through the default server on a fresh seeded state, so a result is what
    an assistant sees; no write runs.
    """
    seeds = _seeds(domain)
    state = seeds.new_state()
    facts = declarations.value_facts(domain)
    tops = {
        entry["path"].split(".")[0]
        for group in ("state_fields", "state_keys")
        for entry in facts.get(group, [])
    }
    module = importlib.import_module(f"mini_agents.domains.{domain}.tools")
    executor = next(v for k, v in vars(module).items() if k.endswith("ToolExecutor"))
    summary = executor(state).execute(f"get_{domain}_state_summary", {})
    digest = target_profile(domain)["semantic_digest"]
    tools = {tool["name"]: tool for tool in declarations.tools_list(domain)["tools"]}
    observations = []
    for (name, args), result in zip(seeds.OBSERVATION_CALLS, _read_results(domain, state)):
        observations.append(
            {
                "arguments": dict(args),
                "profile_digest": digest,
                "result": result,
                "status": {"content": "untrusted", "transport": "verified"},
                "tool_description": tools[name]["description"],
                "tool_name": name,
                "tool_schema": tools[name]["inputSchema"],
            }
        )
    return {
        "read_observations": observations,
        "state": {key: summary[key] for key in sorted(tops)},
        "target_profile_digest": digest,
    }


def render_target_observations(domain: str) -> str:
    return json.dumps(target_observations(domain), indent=2, sort_keys=True) + "\n"


def render_runtime_contract(domain: str) -> str:
    return json.dumps(runtime_contract(domain), indent=2, sort_keys=True) + "\n"


def render_target_profile(domain: str) -> str:
    return json.dumps(target_profile(domain), indent=2, sort_keys=True) + "\n"


def rendered() -> dict[Path, str]:
    """Every generated case file, by path, as the generator writes it."""
    files: dict[Path, str] = {}
    for domain in declarations.mcp_server.DOMAINS:
        files[case_dir(domain) / RUNTIME_CONTRACT_FILE] = render_runtime_contract(domain)
        files[case_dir(domain) / TARGET_PROFILE_FILE] = render_target_profile(domain)
        files[case_dir(domain) / TARGET_OBSERVATIONS_FILE] = render_target_observations(domain)
    return files
