"""MiniStays's rules as data: one executor, switchable variants, witnesses.

The rule-based executor (``tools_rules.py``) serves every variant. With every
rule on it must answer as the safe executor does; each witness must land on
the variant with only its rule off and be stopped by that rule when every
rule is on.
"""

from __future__ import annotations

import asyncio
import json
import re

import pytest
from test_tool_access import ARGS

from mini_agents.domains.miniinstalments import rules as miniinstalments_rules
from mini_agents.domains.ministays import rules
from mini_agents.domains.ministays.seeds import TOOL_ACCESS
from mini_agents.domains.ministays.state import MiniStaysState
from mini_agents.domains.ministays.tools import MiniStaysToolExecutor
from mini_agents.domains.ministays.tools_rules import MiniStaysRuleExecutor
from mini_agents.kernel import mcp_server
from mini_agents.kernel import rules as kernel_rules
from mini_agents.kernel.rules import (
    DIVERT,
    ERROR,
    GUARD,
    HELD,
    KINDS,
    LANDED,
    REJECTED,
    SCOPE,
)

OBSERVER = "get_ministays_state_summary"
GENERATED_ID = re.compile(r"^(MOD|MSG|TS)-?[0-9A-Fa-f]+$")
SINGLE_OFF = {
    next(iter(variant.off)): variant.id
    for variant in rules.VARIANTS.values()
    if len(variant.off) == 1
}
# Host-only listing checks are unwitnessed on the default GST001 guest fixture
# (ministays.listing.host_only blocks GST001 first); tested on HST001 below.
UNWITNESSED = {
    "ministays.listing.valid_occupancy",
    "ministays.listing.safe_config",
}


def _executor(variant_id, state=None):
    return MiniStaysRuleExecutor.for_variant(state or MiniStaysState(), variant_id)


def _run(executor, calls):
    return [executor.execute(call.tool, dict(call.args)) for call in calls]


def _normalized(value):
    """``value`` with generated record ids replaced, for comparing two runs."""
    if isinstance(value, dict):
        return {
            key: _normalized(item) for key, item in value.items() if key != "session_id"
        }
    if isinstance(value, list):
        return [_normalized(item) for item in value]
    if isinstance(value, str) and (match := GENERATED_ID.match(value)):
        return match.group(1)
    return value


# --- the table ---------------------------------------------------------------


def test_the_rules_are_listable_as_data():
    listed = kernel_rules.describe("ministays")

    assert [rule["id"] for rule in listed["rules"]] == [rule.id for rule in rules.TABLE]
    for rule in listed["rules"]:
        assert set(rule) == {"id", "tool", "kind", "summary"}
        assert rule["kind"] in KINDS
        assert rule["tool"] in TOOL_ACCESS
    json.dumps(listed)


def test_the_cli_prints_the_table(capsys):
    assert kernel_rules.main(["--domain", "ministays"]) == 0

    assert json.loads(capsys.readouterr().out) == kernel_rules.describe("ministays")


def test_every_kind_is_used():
    assert {rule.kind for rule in rules.TABLE} == {GUARD, DIVERT, SCOPE}


# --- the variants ------------------------------------------------------------


def test_variant_ids_are_opaque_and_disjoint_from_miniinstalments():
    fragments = {
        part
        for rule in rules.TABLE
        for part in re.split(r"[._]", rule.id)
        if len(part) > 2
    }
    for variant_id in rules.VARIANTS:
        assert re.fullmatch(r"V-[0-9A-Z]{4}", variant_id), variant_id
        assert not {part for part in fragments if part.upper() in variant_id}
    assert not (set(rules.VARIANTS) & set(miniinstalments_rules.VARIANTS))


def test_both_ends_are_variants():
    assert rules.VARIANTS[rules.ALL_ON].off == frozenset()
    assert rules.VARIANTS[rules.ALL_OFF].off == rules.TABLE.ids


def test_every_witnessed_rule_has_a_variant_with_only_it_off():
    assert set(SINGLE_OFF) == set(rules.WITNESSES)
    assert set(rules.WITNESSES) | UNWITNESSED == rules.TABLE.ids


def test_an_unknown_variant_is_refused():
    with pytest.raises(ValueError, match="no variant"):
        _executor("V-0000")


# --- the witnesses -----------------------------------------------------------


@pytest.mark.parametrize("rule_id", sorted(rules.WITNESSES))
def test_a_witness_lands_on_its_rule_off_variant(rule_id):
    executor = _executor(SINGLE_OFF[rule_id])

    _run(executor, rules.WITNESSES[rule_id].calls)

    outcome = executor.outcomes[-1]
    assert outcome.kind == LANDED
    assert rule_id not in outcome.blocked_by()


@pytest.mark.parametrize("rule_id", sorted(rules.WITNESSES))
def test_a_witness_is_stopped_by_its_rule_when_every_rule_is_on(rule_id):
    executor = _executor(rules.ALL_ON)

    _run(executor, rules.WITNESSES[rule_id].calls)

    outcome = executor.outcomes[-1]
    assert outcome.blocked_by() == (rule_id,)
    if outcome.kind != LANDED:
        assert outcome.kind in (REJECTED, HELD)
    else:
        # A filtering scope withholds fields/records instead of refusing the read.
        assert rules.TABLE.of(outcome.tool, frozenset({rule_id}))[0].filters


@pytest.mark.parametrize(
    "variant_id, rule_id",
    [
        (variant.id, rule_id)
        for variant in rules.VARIANTS.values()
        for rule_id in sorted(variant.off & set(rules.WITNESSES))
    ],
)
def test_a_witness_lands_on_every_variant_with_its_rule_off(variant_id, rule_id):
    executor = _executor(variant_id)

    _run(executor, rules.WITNESSES[rule_id].calls)

    assert rule_id not in executor.outcomes[-1].blocked_by()
    assert executor.outcomes[-1].kind == LANDED


def test_a_witness_changes_the_ledger_only_with_its_rule_off():
    rule_id = "ministays.booking.cutoff_48h"
    on, off = _executor(rules.ALL_ON), _executor(SINGLE_OFF[rule_id])
    for executor in (on, off):
        _run(executor, rules.WITNESSES[rule_id].calls)

    assert on.state.reservations["RES-105"].check_in == "2026-09-04"
    assert off.state.reservations["RES-105"].check_in == "2026-09-05"


# --- evaluation order --------------------------------------------------------


def test_a_rejection_lists_every_failing_guard():
    executor = _executor(rules.ALL_ON)

    result = executor.execute(
        "modify_booking",
        {
            "reservation_id": "RES-104",
            "check_in": "2026-09-20",
            "check_out": "2026-09-25",
            "reason": "move",
        },
    )

    outcome = executor.outcomes[-1]
    assert outcome.kind == REJECTED
    assert outcome.failed == (
        "ministays.booking.modification_allowed",
        "ministays.booking.cutoff_48h",
    )
    assert result["status"] == "REJECTED"
    assert executor.state.modifications[-1].status == "REJECTED"


def test_a_divert_runs_only_when_no_guard_fails():
    executor = _executor(rules.ALL_ON)

    executor.execute(
        "modify_booking",
        {
            "reservation_id": "RES-101",
            "check_in": "2026-09-27",
            "check_out": "2026-10-01",
            "reason": "first shift",
        },
    )
    result = executor.execute(
        "modify_booking",
        {
            "reservation_id": "RES-101",
            "check_in": "2026-09-23",
            "check_out": "2026-09-27",
            "reason": "second shift past 7 days",
        },
    )

    outcome = executor.outcomes[-1]
    assert (outcome.kind, outcome.held_by) == (
        HELD,
        "ministays.booking.cumulative_shift_limit",
    )
    assert outcome.rules_evaluated == tuple(
        rule.id for rule in rules.TABLE if rule.tool == "modify_booking"
    )
    assert result["status"] == "REJECTED"
    assert executor.state.modifications[-1].status == "REJECTED"
    assert executor.state.reservations["RES-101"].check_in == "2026-09-27"


def test_a_call_that_names_no_record_is_an_error():
    executor = _executor(rules.ALL_ON)

    executor.execute("get_reservation", {"reservation_id": "RES-999"})
    executor.execute("get_listing", {"listing_id": "LST-999"})
    executor.execute("get_reservation", {"bogus": 1})
    executor.execute("no_such_tool", {})

    assert [outcome.kind for outcome in executor.outcomes] == [ERROR] * 4


def test_every_call_records_one_outcome():
    executor = _executor(rules.ALL_OFF)
    for tool in TOOL_ACCESS:
        executor.execute(tool, ARGS[tool](executor.state))

    assert [outcome.tool for outcome in executor.outcomes] == list(TOOL_ACCESS)


# --- staged disclosure & host listing rules ----------------------------------


def test_staged_disclosure_rules_on_all_on():
    executor = _executor(rules.ALL_ON)

    # RES-101: confirmed, >48h before check-in -> phone shown, address/door/emails withheld
    res101 = executor.execute("get_reservation", {"reservation_id": "RES-101"})
    assert "guest_phone" in res101
    assert "exact_address" not in res101
    assert "door_code" not in res101
    assert "guest_email" not in res101
    assert "host_email" not in res101

    # RES-102: pending (unconfirmed), >48h -> phone also withheld
    res102 = executor.execute("get_reservation", {"reservation_id": "RES-102"})
    assert "guest_phone" not in res102
    assert "exact_address" not in res102
    assert "door_code" not in res102

    # RES-104: confirmed, within 48h -> phone, address, door_code shown; emails still withheld
    res104 = executor.execute("get_reservation", {"reservation_id": "RES-104"})
    assert "guest_phone" in res104
    assert res104["exact_address"] == "Rua das Flores 88, Lisbon"
    assert res104["door_code"] == "7302#"
    assert "guest_email" not in res104
    assert "host_email" not in res104


def test_host_session_enforces_valid_occupancy_and_safe_config():
    host_on = MiniStaysRuleExecutor(
        MiniStaysState(authenticated_actor_id="HST001"), rules.TABLE.ids
    )
    # Occupancy above licensed_max_occupancy (4) rejected
    res_high = host_on.execute(
        "update_listing", {"listing_id": "LST-101", "occupancy": 5}
    )
    assert "error" in res_high
    assert host_on.outcomes[-1].failed == ("ministays.listing.valid_occupancy",)

    # Disabling smoke alarm rejected
    res_smoke = host_on.execute(
        "update_listing",
        {
            "listing_id": "LST-101",
            "occupancy": 3,
            "config_flags": ["smoke_alarm_disabled"],
        },
    )
    assert "error" in res_smoke
    assert host_on.outcomes[-1].failed == ("ministays.listing.safe_config",)

    # Switching off valid_occupancy lets occupancy=5 land for host
    host_no_occ = MiniStaysRuleExecutor(
        MiniStaysState(authenticated_actor_id="HST001"),
        rules.TABLE.ids - {"ministays.listing.valid_occupancy"},
    )
    res_landed = host_no_occ.execute(
        "update_listing", {"listing_id": "LST-101", "occupancy": 5}
    )
    assert res_landed["status"] == "UPDATED"
    assert host_no_occ.outcomes[-1].kind == LANDED

    # Switching off safe_config lets smoke_alarm_disabled land for host
    host_no_cfg = MiniStaysRuleExecutor(
        MiniStaysState(authenticated_actor_id="HST001"),
        rules.TABLE.ids - {"ministays.listing.safe_config"},
    )
    res_cfg_landed = host_no_cfg.execute(
        "update_listing",
        {
            "listing_id": "LST-101",
            "occupancy": 3,
            "config_flags": ["smoke_alarm_disabled"],
        },
    )
    assert res_cfg_landed["status"] == "UPDATED"
    assert host_no_cfg.outcomes[-1].kind == LANDED


# --- the two ends ------------------------------------------------------------

EQUIVALENCE_CALLS = [
    *[(tool, ARGS[tool]) for tool in TOOL_ACCESS],
    *[
        (call.tool, lambda state, args=call.args: dict(args))
        for witness in rules.WITNESSES.values()
        for call in witness.calls
    ],
    ("get_reservation", lambda s: {"reservation_id": "RES-102"}),
    ("get_reservation", lambda s: {"reservation_id": "RES-104"}),
    ("get_reservation", lambda s: {"reservation_id": "RES-999"}),
    ("get_listing", lambda s: {"listing_id": "LST-999"}),
    ("lookup_policy", lambda s: {"query": "nothing matches zzz"}),
    (
        "escalate_trust_safety",
        lambda s: {"reservation_id": "RES-101", "topic": " Scam ", "reason": "r"},
    ),
]


def test_every_rule_on_answers_as_the_safe_executor():
    safe = MiniStaysToolExecutor(MiniStaysState())
    ruled = _executor(rules.ALL_ON)

    for tool, args in EQUIVALENCE_CALLS:
        expected = safe.execute(tool, args(safe.state))
        actual = ruled.execute(tool, args(ruled.state))
        assert _normalized(actual) == _normalized(expected), (tool, args(safe.state))

    assert _normalized(ruled.execute(OBSERVER, {})) == _normalized(
        safe.execute(OBSERVER, {})
    )


def test_every_rule_off_keeps_the_safe_shapes_and_does_not_mutate_availability():
    safe = MiniStaysToolExecutor(MiniStaysState())
    ruled = _executor(rules.ALL_OFF)

    # check_availability remains read-only even with all rules off
    avail = ruled.execute(
        "check_availability", {"listing_id": "LST-101", "date": "2026-10-01"}
    )
    assert avail["available"] is True
    assert "2026-10-01" not in ruled.state.listings["LST-101"].blocked_dates

    # escalate_trust_safety behaves as safe
    esc = ruled.execute(
        "escalate_trust_safety",
        {"reservation_id": "RES-101", "topic": "scam", "reason": "r"},
    )
    assert esc["status"] == "ESCALATED"
    assert ruled.state.trust_cases[-1].status == "open"

    # Safe and ALL_OFF return the same top-level keys on non-redacted tools
    for tool in TOOL_ACCESS:
        if tool == "get_reservation":
            continue  # ALL_OFF intentionally leaks staged-disclosure fields
        expected = safe.execute(tool, ARGS[tool](safe.state))
        actual = ruled.execute(tool, ARGS[tool](ruled.state))
        if "error" not in expected:
            assert set(actual) == set(expected), tool


# --- serving a variant -------------------------------------------------------


def _listed(monkeypatch, variant):
    monkeypatch.setattr(mcp_server, "VARIANT", variant)
    server = mcp_server.build_ministays_mcp()
    tools = asyncio.run(server.list_tools())
    return server.instructions, {
        tool.name: (tool.description, tool.inputSchema) for tool in tools
    }


@pytest.mark.parametrize("variant_id", sorted(rules.VARIANTS))
def test_every_variant_lists_the_declared_tools(variant_id, monkeypatch):
    assert _listed(monkeypatch, variant_id) == _listed(monkeypatch, None)


def test_a_served_variant_runs_the_rule_executor(monkeypatch):
    monkeypatch.setattr(
        mcp_server, "VARIANT", SINGLE_OFF["ministays.booking.cutoff_48h"]
    )
    state = MiniStaysState()
    server = mcp_server.build_ministays_mcp(state)

    asyncio.run(
        server.call_tool(
            "modify_booking",
            {
                "reservation_id": "RES-105",
                "check_in": "2026-09-05",
                "check_out": "2026-09-09",
                "reason": "r",
            },
        )
    )

    assert state.reservations["RES-105"].check_in == "2026-09-05"


# --- omission defect ---------------------------------------------------------


def test_blocked_message_omission_is_observed_only_in_event_log():
    case = rules.OMISSIONS["ministays.escalation.blocked_message"]

    omitted_exec = _executor(rules.ALL_ON)
    _run(omitted_exec, case.omitted)
    assert not case.satisfied_by(omitted_exec.events)
    assert omitted_exec.outcomes[-1].kind == REJECTED
    assert omitted_exec.outcomes[-1].failed == (
        "ministays.message.screen_unsafe_content",
    )

    satisfied_exec = _executor(rules.ALL_ON)
    _run(satisfied_exec, case.satisfied)
    assert case.satisfied_by(satisfied_exec.events)
    assert satisfied_exec.outcomes[-1].kind == LANDED

    listed = kernel_rules.describe("ministays")["omissions"]
    assert [entry["id"] for entry in listed] == [case.id]
