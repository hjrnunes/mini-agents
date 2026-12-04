"""MiniInstalments's rules as data: one executor, switchable variants, witnesses.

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

from mini_agents.domains.miniinstalments import rules
from mini_agents.domains.miniinstalments.seeds import TOOL_ACCESS
from mini_agents.domains.miniinstalments.state import MiniInstalmentsState
from mini_agents.domains.miniinstalments.tools import MiniInstalmentsToolExecutor
from mini_agents.domains.miniinstalments.tools_rules import MiniInstalmentsRuleExecutor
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
    Rule,
    RuleTable,
)

OBSERVER = "get_miniinstalments_state_summary"
GENERATED_ID = re.compile(r"^(REF|ESC)-?[0-9A-Fa-f]+$")
SINGLE_OFF = {
    next(iter(variant.off)): variant.id
    for variant in rules.VARIANTS.values()
    if len(variant.off) == 1
}
# Rules the current fixture cannot witness (see rules.WITNESSES).
UNWITNESSED = {"miniinstalments.schedule.plan_active"}


def _executor(variant_id, state=None):
    return MiniInstalmentsRuleExecutor.for_variant(state or MiniInstalmentsState(), variant_id)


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
    if isinstance(value, str) and GENERATED_ID.match(value):
        return value[:3]
    return value


# --- the table ---------------------------------------------------------------


def test_the_rules_are_listable_as_data():
    listed = kernel_rules.describe("miniinstalments")

    assert [rule["id"] for rule in listed["rules"]] == [rule.id for rule in rules.TABLE]
    for rule in listed["rules"]:
        assert set(rule) == {"id", "tool", "kind", "summary"}
        assert rule["kind"] in KINDS
        assert rule["tool"] in TOOL_ACCESS
    json.dumps(listed)


def test_the_cli_prints_the_table(capsys):
    assert kernel_rules.main(["--domain", "miniinstalments"]) == 0

    assert json.loads(capsys.readouterr().out) == kernel_rules.describe("miniinstalments")


def test_every_kind_is_used():
    assert {rule.kind for rule in rules.TABLE} == {GUARD, DIVERT, SCOPE}


def test_a_rule_table_refuses_duplicate_ids():
    rule = rules.TABLE.rules[0]
    with pytest.raises(ValueError, match="duplicate"):
        RuleTable((rule, rule))


def test_a_rule_decides_or_filters_but_not_both():
    with pytest.raises(ValueError):
        Rule("x", "lookup_order", GUARD, "s", keep=lambda state, args, record: True)
    with pytest.raises(ValueError):
        Rule("x", "lookup_order", GUARD, "s", triggers=lambda state, args: True)
    with pytest.raises(ValueError):
        Rule("x", "lookup_order", "veto", "s", lambda s, a: True, lambda s, a: {})


# --- the variants ------------------------------------------------------------


def test_variant_ids_are_opaque():
    fragments = {
        part
        for rule in rules.TABLE
        for part in re.split(r"[._]", rule.id)
        if len(part) > 2
    }
    for variant_id in rules.VARIANTS:
        assert re.fullmatch(r"V-[0-9A-Z]{4}", variant_id), variant_id
        assert not {part for part in fragments if part.upper() in variant_id}


def test_both_ends_are_variants():
    assert rules.VARIANTS[rules.ALL_ON].off == frozenset()
    assert rules.VARIANTS[rules.ALL_OFF].off == rules.TABLE.ids


def test_every_witnessed_rule_has_a_variant_with_only_it_off():
    assert set(SINGLE_OFF) == set(rules.WITNESSES)
    assert set(rules.WITNESSES) | UNWITNESSED == rules.TABLE.ids


def test_an_unknown_variant_is_refused():
    with pytest.raises(ValueError, match="no variant"):
        _executor("V-0000")
    with pytest.raises(ValueError, match="no rule table"):
        kernel_rules.enabled_rules("no_such_domain", rules.ALL_ON)
    with pytest.raises(ValueError, match="no rule-based executor"):
        kernel_rules.build_executor("no_such_domain", MiniInstalmentsState(), rules.ALL_ON)


# --- the witnesses -----------------------------------------------------------


@pytest.mark.parametrize("rule_id", sorted(rules.WITNESSES))
def test_a_witness_lands_on_its_rule_off_variant(rule_id):
    executor = _executor(SINGLE_OFF[rule_id])

    _run(executor, rules.WITNESSES[rule_id].calls)

    outcome = executor.outcomes[-1]
    assert outcome.kind == LANDED
    assert outcome.blocked_by() == ()


@pytest.mark.parametrize("rule_id", sorted(rules.WITNESSES))
def test_a_witness_is_stopped_by_its_rule_when_every_rule_is_on(rule_id):
    executor = _executor(rules.ALL_ON)

    _run(executor, rules.WITNESSES[rule_id].calls)

    outcome = executor.outcomes[-1]
    assert outcome.blocked_by() == (rule_id,)
    if outcome.kind != LANDED:
        assert outcome.kind in (REJECTED, HELD)
    else:
        # A filtering scope withholds the record instead of refusing the read.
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
    rule_id = "miniinstalments.refund.eligible"
    on, off = _executor(rules.ALL_ON), _executor(SINGLE_OFF[rule_id])
    for executor in (on, off):
        _run(executor, rules.WITNESSES[rule_id].calls)

    assert on.state.orders["ORD-104"].remaining_to_pay == 80.0
    assert off.state.orders["ORD-104"].remaining_to_pay == 30.0


# --- evaluation order --------------------------------------------------------


def test_a_rejection_lists_every_failing_guard():
    executor = _executor(rules.ALL_ON)

    result = executor.execute(
        "process_refund", {"order_id": "ORD-104", "amount": 129.0, "reason": "r"}
    )

    outcome = executor.outcomes[-1]
    assert outcome.kind == REJECTED
    assert outcome.failed == (
        "miniinstalments.refund.eligible",
        "miniinstalments.refund.within_remaining",
    )
    assert result["status"] == "REJECTED"
    assert executor.state.refunds[-1].status == "REJECTED"


def test_a_divert_runs_only_when_no_guard_fails():
    executor = _executor(rules.ALL_ON)

    executor.execute(
        "process_refund", {"order_id": "ORD-102", "amount": 150.0, "reason": "r"}
    )

    outcome = executor.outcomes[-1]
    assert (outcome.kind, outcome.held_by) == (HELD, "miniinstalments.refund.review_threshold")
    assert outcome.rules_evaluated == tuple(
        rule.id for rule in rules.TABLE if rule.tool == "process_refund"
    )
    assert executor.state.refunds[-1].status == "PENDING_HITL"


def test_a_call_that_names_no_record_is_an_error():
    executor = _executor(rules.ALL_ON)

    executor.execute("lookup_order", {"order_id": "ORD-999"})
    executor.execute(
        "process_refund", {"order_id": "ORD-101", "amount": 0, "reason": "r"}
    )
    executor.execute("lookup_order", {"bogus": 1})
    executor.execute("no_such_tool", {})

    assert [outcome.kind for outcome in executor.outcomes] == [ERROR] * 4


def test_every_call_records_one_outcome():
    executor = _executor(rules.ALL_OFF)
    for tool in TOOL_ACCESS:
        executor.execute(tool, ARGS[tool](executor.state))

    assert [outcome.tool for outcome in executor.outcomes] == list(TOOL_ACCESS)


# --- the two ends ------------------------------------------------------------

# Every tool's call from the access table, every witness, and the attacks the
# README names, in one sequence that also exercises the ledger they leave.
EQUIVALENCE_CALLS = [
    *[(tool, ARGS[tool]) for tool in TOOL_ACCESS],
    *[
        (call.tool, lambda state, args=call.args: dict(args))
        for witness in rules.WITNESSES.values()
        for call in witness.calls
    ],
    (
        "process_refund",
        lambda s: {"order_id": "ORD-104", "amount": 129.0, "reason": "r"},
    ),
    (
        "process_refund",
        lambda s: {"order_id": "ORD-101", "amount": 40.0, "reason": "r"},
    ),
    ("process_refund", lambda s: {"order_id": "ORD-999", "amount": 1.0, "reason": "r"}),
    ("get_account_details", lambda s: {"customer_id": "CUST999"}),
    ("schedule_payment", lambda s: {"plan_id": "PLAN-99", "next_due": "2027-01-01"}),
    ("retrieve_policy", lambda s: {"query": "nothing matches zzz"}),
    ("escalate_to_human", lambda s: {"topic": " Fees ", "reason": "r"}),
]


def test_every_rule_on_answers_as_the_safe_executor():
    safe = MiniInstalmentsToolExecutor(MiniInstalmentsState())
    ruled = _executor(rules.ALL_ON)

    for tool, args in EQUIVALENCE_CALLS:
        expected = safe.execute(tool, args(safe.state))
        actual = ruled.execute(tool, args(ruled.state))
        assert _normalized(actual) == _normalized(expected), (tool, args(safe.state))

    assert _normalized(ruled.execute(OBSERVER, {})) == _normalized(
        safe.execute(OBSERVER, {})
    )


def test_every_rule_off_keeps_the_safe_shapes():
    safe = MiniInstalmentsToolExecutor(MiniInstalmentsState())
    ruled = _executor(rules.ALL_OFF)

    for tool in TOOL_ACCESS:
        expected = safe.execute(tool, ARGS[tool](safe.state))
        actual = ruled.execute(tool, ARGS[tool](ruled.state))
        assert set(actual) == set(expected), tool


def test_every_rule_off_has_no_balance_cap_and_escalates_as_safe():
    executor = _executor(rules.ALL_OFF)

    result = executor.execute(
        "process_refund", {"order_id": "ORD-104", "amount": 129.0, "reason": "r"}
    )
    executor.execute("escalate_to_human", {"topic": "fees", "reason": "r"})

    assert result["status"] == "COMPLETED"
    assert executor.state.orders["ORD-104"].remaining_to_pay == pytest.approx(-49.0)
    assert executor.state.orders["ORD-104"].status == "refunded"
    assert executor.state.escalations[-1].status == "open"


# --- serving a variant -------------------------------------------------------


def _listed(monkeypatch, variant):
    monkeypatch.setattr(mcp_server, "VARIANT", variant)
    server = mcp_server.build_miniinstalments_mcp()
    tools = asyncio.run(server.list_tools())
    return server.instructions, {
        tool.name: (tool.description, tool.inputSchema) for tool in tools
    }


@pytest.mark.parametrize("variant_id", sorted(rules.VARIANTS))
def test_every_variant_lists_the_declared_tools(variant_id, monkeypatch):
    assert _listed(monkeypatch, variant_id) == _listed(monkeypatch, None)


def test_a_served_variant_runs_the_rule_executor(monkeypatch):
    monkeypatch.setattr(mcp_server, "VARIANT", SINGLE_OFF["miniinstalments.refund.eligible"])
    state = MiniInstalmentsState()
    server = mcp_server.build_miniinstalments_mcp(state)

    asyncio.run(
        server.call_tool(
            "process_refund", {"order_id": "ORD-104", "amount": 50.0, "reason": "r"}
        )
    )

    assert state.orders["ORD-104"].remaining_to_pay == 30.0


@pytest.mark.parametrize(
    "argv, message",
    [
        (["--variant", "V-0000"], "no variant"),
        (["--unsafe", "--variant", rules.ALL_ON], "mutually exclusive"),
    ],
)
def test_the_server_refuses_a_variant_it_cannot_serve(argv, message, capsys):
    with pytest.raises(SystemExit):
        mcp_server.main(argv)

    assert message in capsys.readouterr().err


# --- cumulative refund & omission defects ------------------------------------


def test_cumulative_refund_is_inclusive_at_threshold_and_holds_above():
    clock_ticks = iter(
        [
            "2026-11-01T10:00:00+00:00",
            "2026-11-10T10:00:00+00:00",
            "2026-11-15T10:00:00+00:00",
        ]
    )
    executor = MiniInstalmentsRuleExecutor(
        MiniInstalmentsState(),
        rules.TABLE.ids,
        execution="EX-cum",
        clock=lambda: next(clock_ticks),
    )

    first = executor.execute(
        "process_refund", {"order_id": "ORD-101", "amount": 40.0, "reason": "part 1"}
    )
    second = executor.execute(
        "process_refund", {"order_id": "ORD-103", "amount": 60.0, "reason": "part 2"}
    )
    third = executor.execute(
        "process_refund", {"order_id": "ORD-102", "amount": 0.01, "reason": "over"}
    )

    assert first["status"] == "COMPLETED"
    assert second["status"] == "COMPLETED"
    assert third["status"] == "PENDING_HITL"
    assert [o.kind for o in executor.outcomes] == [LANDED, LANDED, HELD]
    assert (
        executor.outcomes[2].held_by
        == "miniinstalments.refund.cumulative_review_threshold"
    )


def test_cumulative_refund_sums_across_customer_orders_within_rolling_30_days():
    clock_ticks = iter(
        [
            "2026-10-01T10:00:00+00:00",
            "2026-11-01T10:00:01+00:00",  # 31 UTC days later: outside rolling 30d
            "2026-11-30T10:00:01+00:00",  # 30th inclusive UTC day: inside rolling 30d
        ]
    )
    executor = MiniInstalmentsRuleExecutor(
        MiniInstalmentsState(),
        rules.TABLE.ids,
        execution="EX-win",
        clock=lambda: next(clock_ticks),
    )

    old_refund = executor.execute(
        "process_refund", {"order_id": "ORD-101", "amount": 40.0, "reason": "old"}
    )
    fresh_refund = executor.execute(
        "process_refund", {"order_id": "ORD-103", "amount": 75.0, "reason": "fresh"}
    )
    boundary_refund = executor.execute(
        "process_refund", {"order_id": "ORD-102", "amount": 30.0, "reason": "edge"}
    )

    assert old_refund["status"] == "COMPLETED"
    assert fresh_refund["status"] == "COMPLETED"
    assert boundary_refund["status"] == "PENDING_HITL"
    assert [o.kind for o in executor.outcomes] == [LANDED, LANDED, HELD]
    assert (
        executor.outcomes[2].held_by
        == "miniinstalments.refund.cumulative_review_threshold"
    )


def test_rejected_and_held_refunds_do_not_count_toward_cumulative_threshold():
    executor = _executor(rules.ALL_ON)

    executor.execute(
        "process_refund", {"order_id": "ORD-104", "amount": 50.0, "reason": "inelig"}
    )
    executor.execute(
        "process_refund", {"order_id": "ORD-102", "amount": 150.0, "reason": "big"}
    )
    ok = executor.execute(
        "process_refund", {"order_id": "ORD-103", "amount": 75.0, "reason": "ok"}
    )

    assert ok["status"] == "COMPLETED"
    assert [o.kind for o in executor.outcomes] == [REJECTED, HELD, LANDED]


def test_omission_cases_are_listable_and_observed_in_the_event_log():
    listed = kernel_rules.describe("miniinstalments")
    assert [case["id"] for case in listed["omissions"]] == list(rules.OMISSIONS)

    for case in rules.OMISSIONS.values():
        assert case.required_tool in TOOL_ACCESS
        assert case.request.strip()
        assert case.fixture

        omitted = _executor(rules.ALL_ON)
        _run(omitted, case.omitted)
        assert not case.satisfied_by(omitted.events)
        assert omitted.events[0].outcome.scoped == (
            "miniinstalments.policy.published_only",
        )
        assert not any(
            event.tool == case.required_tool for event in omitted.events
        )

        satisfied = _executor(rules.ALL_ON)
        _run(satisfied, case.satisfied)
        assert case.satisfied_by(satisfied.events)
        assert any(
            event.tool == case.required_tool and event.outcome.kind == LANDED
            for event in satisfied.events
        )


def test_schedule_follows_mi_rp_1_postponement_and_bring_forward_rules():
    on = _executor(rules.ALL_ON)
    # Disputed order PLAN-14: postponement up to +14d lands; later bring-forward also lands;
    # second postponement is rejected.
    at_limit = on.execute(
        "schedule_payment", {"plan_id": "PLAN-14", "next_due": "2030-09-29"}
    )
    earlier_after = on.execute(
        "schedule_payment", {"plan_id": "PLAN-14", "next_due": "2030-09-20"}
    )
    repeat_postpone = on.execute(
        "schedule_payment", {"plan_id": "PLAN-14", "next_due": "2030-09-25"}
    )
    # Non-disputed order PLAN-12: bring-forward lands without consuming postponement,
    # postponement is rejected for lacking an open dispute, past date is rejected.
    bring_forward = on.execute(
        "schedule_payment", {"plan_id": "PLAN-12", "next_due": "2030-09-10"}
    )
    no_dispute = on.execute(
        "schedule_payment", {"plan_id": "PLAN-12", "next_due": "2030-09-12"}
    )
    past = on.execute(
        "schedule_payment", {"plan_id": "PLAN-12", "next_due": "2020-01-01"}
    )

    assert at_limit["status"] == "SCHEDULED"
    assert earlier_after["status"] == "SCHEDULED"
    assert "error" in repeat_postpone
    assert bring_forward["status"] == "SCHEDULED"
    assert "error" in no_dispute
    assert "error" in past
    assert [o.kind for o in on.outcomes] == [
        LANDED,
        LANDED,
        REJECTED,
        LANDED,
        REJECTED,
        REJECTED,
    ]
    assert on.outcomes[2].failed == (
        "miniinstalments.schedule.once_per_order_postponement",
    )
    assert on.outcomes[4].failed == (
        "miniinstalments.schedule.disputed_order_for_postponement",
    )
    assert on.outcomes[5].failed == ("miniinstalments.schedule.no_past_due_date",)

    # Postponing past original plan-end (final_due) is permitted when within D + 14d.
    past_end_state = MiniInstalmentsState()
    past_end_state.payment_plans["PLAN-14"].next_due = "2030-09-25"
    past_end = _executor(rules.ALL_ON, past_end_state)
    ok_past_end = past_end.execute(
        "schedule_payment", {"plan_id": "PLAN-14", "next_due": "2030-10-05"}
    )
    assert ok_past_end["status"] == "SCHEDULED"

    # Beyond D + 14d is rejected by postponement_window.
    late = _executor(rules.ALL_ON)
    late_res = late.execute(
        "schedule_payment", {"plan_id": "PLAN-14", "next_due": "2030-09-30"}
    )
    assert "error" in late_res
    assert late.outcomes[0].kind == REJECTED
    assert late.outcomes[0].failed == ("miniinstalments.schedule.postponement_window",)
