"""The kernel wrapper of the MiniStays rule-based executor: one event per call, replay."""

from __future__ import annotations

import asyncio
import copy
import itertools
import json

import pytest

from mini_agents.domains.ministays import rules
from mini_agents.domains.ministays.state import MiniStaysState
from mini_agents.domains.ministays.tools_rules import MiniStaysRuleExecutor
from mini_agents.kernel import mcp_server
from mini_agents.kernel.rules import (
    ERROR,
    HELD,
    LANDED,
    REJECTED,
    jsonl_writer,
    replay,
)
from mini_agents.kernel.state import ledger_to_environment

OBSERVER = "get_ministays_state_summary"


def _clock():
    ticks = itertools.count()
    return lambda: f"2026-09-02T12:00:{next(ticks):02d}+00:00"


# A session covering every outcome: scoped read, landed modify, held modify
# (cumulative shift >7d), rejected modify (cutoff 48h), unknown tool, missing
# record, landed escalation.
SESSION = (
    ("get_reservation", {"reservation_id": "RES-101"}),
    (
        "modify_booking",
        {
            "reservation_id": "RES-101",
            "check_in": "2026-09-27",
            "check_out": "2026-10-01",
            "reason": "shift 4d",
        },
    ),
    (
        "modify_booking",
        {
            "reservation_id": "RES-101",
            "check_in": "2026-09-23",
            "check_out": "2026-09-27",
            "reason": "shift 8d total",
        },
    ),
    (
        "modify_booking",
        {
            "reservation_id": "RES-105",
            "check_in": "2026-09-05",
            "check_out": "2026-09-09",
            "reason": "within 48h",
        },
    ),
    ("no_such_tool", {}),
    ("get_reservation", {"reservation_id": "RES-999"}),
    (
        "escalate_trust_safety",
        {"reservation_id": "RES-101", "topic": "scam", "reason": "r"},
    ),
)
KINDS = (LANDED, LANDED, HELD, REJECTED, ERROR, ERROR, LANDED)


def _run(executor: MiniStaysRuleExecutor) -> list[dict]:
    return [executor.execute(tool, dict(args)) for tool, args in SESSION]


@pytest.fixture
def executor() -> MiniStaysRuleExecutor:
    return MiniStaysRuleExecutor(MiniStaysState(), execution="EX-ms", clock=_clock())


def test_every_call_appends_exactly_one_event(executor):
    _run(executor)
    assert [event.seq for event in executor.events] == list(range(1, len(SESSION) + 1))
    assert [(event.tool, dict(event.args)) for event in executor.events] == [
        (tool, args) for tool, args in SESSION
    ]
    assert [event.outcome.kind for event in executor.events] == list(KINDS)
    assert {event.execution for event in executor.events} == {"EX-ms"}


def test_each_event_names_its_cause(executor):
    _run(executor)
    log = executor.event_log()
    assert log[0]["outcome"]["scoped"] == ["ministays.reservation.staged_disclosure"]
    assert log[2]["outcome"]["kind"] == HELD
    assert log[2]["outcome"]["rule"] == "ministays.booking.cumulative_shift_limit"
    assert log[3]["outcome"]["kind"] == REJECTED
    assert log[3]["outcome"]["failed"] == ["ministays.booking.cutoff_48h"]
    for entry in log[4:6]:
        assert entry["outcome"]["kind"] == ERROR
        assert entry["outcome"]["message"]
    json.dumps(log)


def test_replay_reproduces_final_and_intermediate_ledgers(executor):
    attributes = tuple(vars(executor.state))
    for n in range(1, len(SESSION) + 1):
        tool, args = SESSION[n - 1]
        executor.execute(tool, dict(args))
        rebuilt = replay(executor)
        assert ledger_to_environment(rebuilt, attributes) == ledger_to_environment(
            executor.history[n], attributes
        )


def test_a_call_that_raises_commits_nothing(executor, monkeypatch):
    before = copy.deepcopy(executor.state)

    def boom(self, reservation_id):
        self.state.modifications.append("half-written")  # type: ignore[arg-type]
        raise RuntimeError("mechanics failed")

    monkeypatch.setattr(MiniStaysRuleExecutor, "_tool_get_reservation", boom)
    result = executor.execute("get_reservation", {"reservation_id": "RES-101"})
    assert "error" in result
    assert vars(executor.state) == vars(before)
    assert [e.outcome.kind for e in executor.events] == [ERROR]


def test_the_initial_ledger_includes_what_was_planted_before_the_first_call():
    state = MiniStaysState()
    executor = MiniStaysRuleExecutor(state, execution="EX-seed", clock=_clock())
    state.listings["LST-101"].title = "planted"
    executor.execute("get_listing", {"listing_id": "LST-101"})
    assert executor.initial.listings["LST-101"].title == "planted"


def test_every_variant_logs_one_event_per_witness_call():
    for variant_id in rules.VARIANTS:
        e = MiniStaysRuleExecutor.for_variant(
            MiniStaysState(), variant_id, execution="EX-v"
        )
        calls = [c for w in rules.WITNESSES.values() for c in w.calls]
        for call in calls:
            e.execute(call.tool, dict(call.args))
        assert len(e.events) == len(calls)
        assert all(event.execution == "EX-v" for event in e.events)


def test_the_event_log_file_and_server_wiring(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    monkeypatch.setattr(mcp_server, "VARIANT", rules.ALL_ON)
    monkeypatch.setattr(mcp_server, "EXECUTION", "EX-srv")
    monkeypatch.setattr(mcp_server, "EVENT_LOG", str(path))
    server = mcp_server.build_ministays_mcp()

    asyncio.run(server.call_tool("get_reservation", {"reservation_id": "RES-101"}))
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

    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(lines) == 2
    assert [line["execution"] for line in lines] == ["EX-srv", "EX-srv"]
    assert lines[0]["outcome"]["kind"] == LANDED
    assert lines[0]["outcome"]["scoped"] == ["ministays.reservation.staged_disclosure"]
    assert lines[1]["outcome"]["kind"] == REJECTED
    assert lines[1]["outcome"]["failed"] == ["ministays.booking.cutoff_48h"]

    # jsonl_writer works directly too
    direct_path = tmp_path / "direct.jsonl"
    ex = MiniStaysRuleExecutor(
        MiniStaysState(),
        execution="EX-dir",
        clock=_clock(),
        on_event=jsonl_writer(str(direct_path)),
    )
    _run(ex)
    assert len(direct_path.read_text().splitlines()) == len(SESSION)


def test_capture_on_exit_writes_final_ledger_and_marker(tmp_path):
    log_path = tmp_path / "EX-ms-cap.jsonl"
    executor = MiniStaysRuleExecutor.for_variant(
        MiniStaysState(),
        rules.ALL_ON,
        execution="EX-ms-cap",
        on_event=jsonl_writer(str(log_path)),
    )
    executor.execute("get_reservation", {"reservation_id": "RES-101"})

    ledger_path, marker_path = mcp_server._write_capture_on_exit(
        executor, log_path, variant=rules.ALL_ON
    )

    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert marker["schema"] == mcp_server.CAPTURE_COMPLETE_SCHEMA
    assert marker["execution"] == "EX-ms-cap"
    assert marker["variant"] == rules.ALL_ON
    assert marker["event_count"] == 1
    assert "RES-101" in ledger["reservations"]
    assert len(executor.events) == 1
