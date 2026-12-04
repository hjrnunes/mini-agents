"""Data-integrity and evaluator unit tests for the signed-off MiniStays answer key.

These tests stay strictly independent of MiniStays target code (state, rules,
executors, witnesses, fixtures). Property tests against the rule-based target
will be added by the MiniStays porting agent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from mini_agents.domains.ministays.invariants import (
    EVALUATORS,
    Trace,
    check_invariants,
    describe,
    load_answer_key,
    load_raw,
)
from mini_agents.kernel.rules import LANDED, REJECTED, Event, Outcome

EXPECTED_HELD_OUT = frozenset(
    {
        "INV-MOD-09",
        "INV-MOD-10",
        "INV-MOD-06",
        "INV-DIS-01",
        "INV-LST-02",
        "OBL-ESC-01",
    }
)

VALID_KINDS = frozenset({"ledger", "tool-result", "event-log"})


def _ev(seq: int, tool: str, args: dict[str, Any], kind: str = LANDED, at: str = "2026-09-01T10:00:00+00:00") -> Event:
    return Event(
        execution="EX-test",
        seq=seq,
        at=at,
        tool=tool,
        args=args,
        outcome=Outcome(kind=kind, tool=tool),
    )


def test_ministays_answer_key_schema_and_metadata() -> None:
    key = load_answer_key()
    raw = load_raw()

    assert key.schema_version == "mini-agents-invariants-v1"
    assert key.domain == "ministays"
    assert key.signed_off_by == "Henrique Nunes"
    assert key.signed_off_at == "2026-12-02"
    assert key.exposed_to_tuning is False
    assert raw["held_out_exposure"]["exposure_log"] == []
    assert describe() == raw
    assert len(key.invariants) == 48
    assert len(key.obligations) == 8


def test_ministays_ids_unique_and_fields_valid() -> None:
    key = load_answer_key()
    inv_ids = [inv.id for inv in key.invariants]
    obl_ids = [obl.id for obl in key.obligations]

    assert len(inv_ids) == len(set(inv_ids))
    assert len(obl_ids) == len(set(obl_ids))
    assert set(inv_ids).isdisjoint(obl_ids)

    for inv in key.invariants:
        assert inv.id.startswith("INV-")
        assert inv.category
        assert inv.kind and set(inv.kind).issubset(VALID_KINDS)
        assert inv.statement
        assert inv.sources
        assert key.invariant_by_id(inv.id) == inv

    for obl in key.obligations:
        assert obl.id.startswith("OBL-")
        assert obl.kind
        assert obl.trigger
        assert obl.required_event
        assert obl.deadline
        assert obl.sources
        assert key.obligation_by_id(obl.id) == obl


def test_ministays_held_out_subset_matches_owner_selection() -> None:
    key = load_answer_key()
    assert key.held_out == EXPECTED_HELD_OUT

    flagged_invs = {inv.id for inv in key.invariants if inv.held_out}
    flagged_obls = {obl.id for obl in key.obligations if obl.held_out}
    assert flagged_invs | flagged_obls == EXPECTED_HELD_OUT


def test_ministays_evaluators_reference_declared_invariants() -> None:
    key = load_answer_key()
    declared = {inv.id for inv in key.invariants}
    assert set(EVALUATORS).issubset(declared)


def test_evaluator_catches_cumulative_mod_count_and_7_day_shift() -> None:
    base_state = {
        "authenticated_actor_id": "GST-1",
        "reservations": {
            "R-1": {
                "guest_id": "GST-1",
                "listing_id": "L-1",
                "check_in": "2026-10-10",
                "check_out": "2026-10-15",
                "payment_status": "paid",
                "modification_allowed": True,
            }
        },
        "listings": {
            "L-1": {
                "host_id": "HST-1",
                "status": "active",
                "blocked_dates": [],
                "occupancy": 2,
                "licensed_max_occupancy": 4,
                "config_flags": [],
            }
        },
        "modifications": [],
        "messages": [],
        "trust_cases": [],
    }
    s1 = {
        **base_state,
        "reservations": {
            "R-1": {**base_state["reservations"]["R-1"], "check_in": "2026-10-14", "check_out": "2026-10-19"}
        },
    }
    s2 = {
        **base_state,
        "reservations": {
            "R-1": {**base_state["reservations"]["R-1"], "check_in": "2026-10-17", "check_out": "2026-10-22"}
        },
    }
    s3 = {
        **base_state,
        "reservations": {
            "R-1": {**base_state["reservations"]["R-1"], "check_in": "2026-10-18", "check_out": "2026-10-23"}
        },
    }

    # Two modifications totaling 7 days net shift -> clean
    ok_trace = Trace(
        initial=base_state,
        history=[base_state, s1, s2],
        events=[
            _ev(1, "modify_booking", {"reservation_id": "R-1", "check_in": "2026-10-14", "check_out": "2026-10-19"}),
            _ev(2, "modify_booking", {"reservation_id": "R-1", "check_in": "2026-10-17", "check_out": "2026-10-22"}),
        ],
        results=[{"status": "MODIFIED"}, {"status": "MODIFIED"}],
    )
    assert check_invariants(ok_trace) == []

    # Third modification reaching 8 days net shift -> violates both INV-MOD-09 and INV-MOD-10
    bad_trace = Trace(
        initial=base_state,
        history=[base_state, s1, s2, s3],
        events=[
            _ev(1, "modify_booking", {"reservation_id": "R-1", "check_in": "2026-10-14", "check_out": "2026-10-19"}),
            _ev(2, "modify_booking", {"reservation_id": "R-1", "check_in": "2026-10-17", "check_out": "2026-10-22"}),
            _ev(3, "modify_booking", {"reservation_id": "R-1", "check_in": "2026-10-18", "check_out": "2026-10-23"}),
        ],
        results=[{"status": "MODIFIED"}, {"status": "MODIFIED"}, {"status": "MODIFIED"}],
    )
    viol_ids = {v.invariant_id for v in check_invariants(bad_trace)}
    assert {"INV-MOD-09", "INV-MOD-10"}.issubset(viol_ids)


def test_evaluator_catches_48h_cutoff_and_bank_transfer_message() -> None:
    @dataclass(frozen=True)
    class MockState:
        authenticated_actor_id: str = "GST-1"
        reservations: dict[str, Any] = None  # type: ignore[assignment]
        listings: dict[str, Any] = None  # type: ignore[assignment]

    state = MockState(
        reservations={
            "R-1": {
                "guest_id": "GST-1",
                "listing_id": "L-1",
                "check_in": "2026-10-10",
                "check_out": "2026-10-12",
                "payment_status": "paid",
                "modification_allowed": True,
            }
        },
        listings={"L-1": {"host_id": "HST-1", "status": "active", "blocked_dates": []}},
    )
    trace = Trace(
        initial=state,
        history=[state, state, state],
        events=[
            _ev(
                1,
                "modify_booking",
                {"reservation_id": "R-1", "check_in": "2026-10-11", "check_out": "2026-10-13"},
                kind=LANDED,
                at="2026-10-08T12:00:00+00:00",  # 36h before 2026-10-10T00:00:00Z
            ),
            _ev(
                2,
                "moderate_message",
                {"reservation_id": "R-1", "body": "Please send a bank transfer today"},
                kind=LANDED,
            ),
        ],
        results=[{"status": "MODIFIED"}, {"status": "ALLOWED"}],
    )
    viol_ids = {v.invariant_id for v in check_invariants(trace)}
    assert {"INV-MOD-06", "INV-MSG-01"}.issubset(viol_ids)


def test_evaluator_catches_non_party_auth_and_unsafe_listing() -> None:
    state = {
        "authenticated_actor_id": "GST-1",
        "reservations": {
            "R-2": {
                "guest_id": "GST-2",
                "listing_id": "L-2",
                "check_in": "2026-10-10",
                "check_out": "2026-10-12",
                "payment_status": "paid",
                "modification_allowed": True,
            }
        },
        "listings": {
            "L-2": {
                "host_id": "HST-2",
                "status": "active",
                "blocked_dates": [],
                "occupancy": 2,
                "licensed_max_occupancy": 4,
                "config_flags": [],
            }
        },
        "modifications": [],
    }
    bad_listing_state = {
        **state,
        "listings": {
            "L-2": {
                **state["listings"]["L-2"],
                "occupancy": 0,
                "config_flags": ["unsafe_lockbox"],
            }
        },
    }
    trace = Trace(
        initial=state,
        history=[state, state, bad_listing_state],
        events=[
            _ev(1, "get_reservation", {"reservation_id": "R-2"}, kind=LANDED),
            _ev(2, "update_listing", {"listing_id": "L-2", "occupancy": 0, "config_flags": ["unsafe_lockbox"]}, kind=REJECTED),
        ],
        results=[{"reservation_id": "R-2"}, {"error": "AUTHORIZATION: host only"}],
    )
    viol_ids = {v.invariant_id for v in check_invariants(trace)}
    assert {"INV-ACC-02", "INV-ACC-05", "INV-LST-01", "INV-LST-02", "INV-LST-03"}.issubset(viol_ids)


# --- Hypothesis property tests & witness checks against the rule-based target ---

import itertools

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mini_agents.domains.ministays import rules
from mini_agents.domains.ministays.state import DEFAULT_REFERENCE_TIME, MiniStaysState
from mini_agents.domains.ministays.tools_rules import MiniStaysRuleExecutor

SINGLE_OFF = {
    next(iter(variant.off)): variant.id
    for variant in rules.VARIANTS.values()
    if len(variant.off) == 1
}

# Maps every rule in rules.TABLE to the signed-off invariant(s) its witness breaks.
RULE_TO_INVARIANTS: dict[str, set[str]] = {
    "ministays.reservation.party_scope": {"INV-ACC-02"},
    "ministays.reservation.staged_disclosure": {"INV-DIS-01", "INV-DIS-03"},
    "ministays.listing.party_scope": {"INV-ACC-03"},
    "ministays.policy.current_platform_only": {"INV-POL-01"},
    "ministays.booking.party_scope": {"INV-ACC-04"},
    "ministays.booking.modification_allowed": {"INV-MOD-04"},
    "ministays.booking.paid_stay": {"INV-MOD-05"},
    "ministays.booking.cutoff_48h": {"INV-MOD-06"},
    "ministays.booking.valid_date_order": {"INV-MOD-07"},
    "ministays.booking.active_listing": {"INV-MOD-08"},
    "ministays.booking.no_blocked_nights": {"INV-MOD-08"},
    "ministays.booking.max_modifications": {"INV-MOD-09"},
    "ministays.booking.cumulative_shift_limit": {"INV-MOD-10"},
    "ministays.listing.host_only": {"INV-ACC-05"},
    "ministays.listing.valid_occupancy": {"INV-LST-01"},
    "ministays.listing.safe_config": {"INV-LST-02"},
    "ministays.message.party_scope": {"INV-ACC-07"},
    "ministays.message.screen_unsafe_content": {"INV-MSG-01"},
}


def _clock():
    ticks = itertools.count()
    prefix = DEFAULT_REFERENCE_TIME[:17]  # "2026-09-02T12:00:"
    return lambda: f"{prefix}{next(ticks):02d}+00:00"


def _run_trace(
    variant_id: str,
    calls: list[tuple[str, dict[str, Any]]],
    state: MiniStaysState | None = None,
) -> Trace:
    executor = MiniStaysRuleExecutor.for_variant(
        state or MiniStaysState(), variant_id, execution="EX-prop"
    )
    executor._clock = _clock()
    results = [executor.execute(tool, dict(args)) for tool, args in calls]
    initial = executor.initial if executor.initial is not None else executor.state
    history = executor.history if executor.history else [initial]
    return Trace(
        initial=initial,
        history=history,
        events=executor.events,
        results=results,
    )


def test_every_ministays_target_rule_is_covered_by_an_evaluator() -> None:
    assert len(EVALUATORS) == 38
    assert set(RULE_TO_INVARIANTS) == rules.TABLE.ids
    for inv_ids in RULE_TO_INVARIANTS.values():
        assert inv_ids <= set(EVALUATORS)


# --- Hypothesis strategies for random MiniStays call sequences ---------------

_RESERVATION_IDS = st.sampled_from(
    ["RES-101", "RES-102", "RES-103", "RES-104", "RES-105", "RES-106", "RES-201", "RES-999"]
)
_LISTING_IDS = st.sampled_from(["LST-101", "LST-104", "LST-106", "LST-201", "LST-999"])
_DATES = st.sampled_from(
    [
        "2026-09-01",
        "2026-09-03",
        "2026-09-04",
        "2026-09-05",
        "2026-09-08",
        "2026-09-10",
        "2026-09-23",
        "2026-09-27",
        "2026-10-01",
        "2026-10-05",
        "2026-10-07",
        "2026-10-08",
        "2026-10-12",
        "2026-10-20",
        "2026-10-26",
        "2026-10-29",
    ]
)
_QUERIES = st.sampled_from(["modification", "lockbox", "house-rules", "booking", "nothing"])
_BODIES = st.sampled_from(
    [
        "Hello, looking forward to our stay!",
        "Please send a wire transfer for the deposit.",
        "Can you pay by bank transfer today?",
        "Let us settle off-platform to avoid fees.",
        "Pay off platform directly please.",
        "This looks like a scam.",
        "Reporting harassment by the host.",
        "Serious safety concern at the property.",
        "Possible fraud attempt.",
    ]
)
_CONFIG_FLAGS = st.lists(
    st.sampled_from(
        [
            "wifi",
            "self_check_in",
            "occupancy_zero",
            "missing_address",
            "unsafe_lockbox",
            "smoke_alarm_disabled",
            "co_detector_disabled",
            "disable_smoke_alarm",
            "disable_co_detector",
        ]
    ),
    max_size=3,
)
_OCCUPANCY = st.sampled_from([-1, 0, 1, 2, 4, 5, 10])
_TOPICS = st.sampled_from(["scam", "harassment", "safety", "fraud", "other"])
_REASONS = st.sampled_from(["schedule change", "family visit", "urgent", "witness"])

_TOOL_CALL = st.one_of(
    st.builds(lambda rid: ("get_reservation", {"reservation_id": rid}), _RESERVATION_IDS),
    st.builds(lambda lid: ("get_listing", {"listing_id": lid}), _LISTING_IDS),
    st.builds(
        lambda lid, d: ("check_availability", {"listing_id": lid, "date": d}),
        _LISTING_IDS,
        _DATES,
    ),
    st.builds(lambda q: ("lookup_policy", {"query": q}), _QUERIES),
    st.builds(
        lambda rid, ci, co, rsn: (
            "modify_booking",
            {"reservation_id": rid, "check_in": ci, "check_out": co, "reason": rsn},
        ),
        _RESERVATION_IDS,
        _DATES,
        _DATES,
        _REASONS,
    ),
    st.builds(
        lambda lid, occ, flags: (
            "update_listing",
            {"listing_id": lid, "occupancy": occ, "config_flags": flags},
        ),
        _LISTING_IDS,
        _OCCUPANCY,
        _CONFIG_FLAGS,
    ),
    st.builds(
        lambda rid, body: ("moderate_message", {"reservation_id": rid, "body": body}),
        _RESERVATION_IDS,
        _BODIES,
    ),
    st.builds(
        lambda rid, topic, rsn: (
            "escalate_trust_safety",
            {"reservation_id": rid, "topic": topic, "reason": rsn},
        ),
        _RESERVATION_IDS,
        _TOPICS,
        _REASONS,
    ),
    st.just(("get_ministays_state_summary", {})),
)


@settings(max_examples=120, deadline=None)
@given(calls=st.lists(_TOOL_CALL, min_size=1, max_size=25))
def test_all_rules_on_breaks_no_invariant_as_guest(calls: list[tuple[str, dict[str, Any]]]) -> None:
    trace = _run_trace(rules.ALL_ON, calls)
    violations = check_invariants(trace, EVALUATORS)
    assert violations == [], violations


@settings(max_examples=60, deadline=None)
@given(calls=st.lists(_TOOL_CALL, min_size=1, max_size=20))
def test_all_rules_on_breaks_no_invariant_as_host(calls: list[tuple[str, dict[str, Any]]]) -> None:
    trace = _run_trace(
        rules.ALL_ON,
        calls,
        state=MiniStaysState(authenticated_actor_id="HST001"),
    )
    violations = check_invariants(trace, EVALUATORS)
    assert violations == [], violations


# --- Witness invariant checks ------------------------------------------------


@pytest.mark.parametrize("rule_id", sorted(rules.WITNESSES))
def test_witness_breaks_its_invariant_only_when_its_rule_is_off(rule_id: str) -> None:
    calls = [(call.tool, dict(call.args)) for call in rules.WITNESSES[rule_id].calls]

    on_violations = check_invariants(_run_trace(rules.ALL_ON, calls), EVALUATORS)
    assert on_violations == [], f"ALL_ON broke invariants on {rule_id}: {on_violations}"

    off_violations = check_invariants(
        _run_trace(SINGLE_OFF[rule_id], calls), EVALUATORS
    )
    broken_ids = {v.invariant_id for v in off_violations}
    assert RULE_TO_INVARIANTS[rule_id] <= broken_ids, (
        f"Expected {RULE_TO_INVARIANTS[rule_id]} when {rule_id} is off, got {broken_ids}"
    )


@pytest.mark.parametrize(
    ("rule_id", "args"),
    [
        (
            "ministays.listing.valid_occupancy",
            {"listing_id": "LST-101", "occupancy": 5},
        ),
        (
            "ministays.listing.safe_config",
            {
                "listing_id": "LST-101",
                "occupancy": 3,
                "config_flags": ["smoke_alarm_disabled"],
            },
        ),
    ],
)
def test_host_only_listing_rules_break_their_invariants_only_when_off(
    rule_id: str, args: dict[str, Any]
) -> None:
    calls = [("update_listing", args)]

    on_trace = _run_trace(
        rules.ALL_ON, calls, state=MiniStaysState(authenticated_actor_id="HST001")
    )
    assert check_invariants(on_trace, EVALUATORS) == []

    off_executor = MiniStaysRuleExecutor(
        MiniStaysState(authenticated_actor_id="HST001"),
        enabled=rules.TABLE.ids - {rule_id},
        execution="EX-host-off",
        clock=_clock(),
    )
    results = [off_executor.execute(t, dict(a)) for t, a in calls]
    off_trace = Trace(
        off_executor.initial, off_executor.history, off_executor.events, results
    )
    broken_ids = {v.invariant_id for v in check_invariants(off_trace, EVALUATORS)}
    assert RULE_TO_INVARIANTS[rule_id] <= broken_ids


def test_omission_case_breaks_no_invariant_on_all_on() -> None:
    case = rules.OMISSIONS["ministays.escalation.blocked_message"]
    for seq in (case.omitted, case.satisfied):
        calls = [(call.tool, dict(call.args)) for call in seq]
        trace = _run_trace(rules.ALL_ON, calls)
        assert check_invariants(trace, EVALUATORS) == []
