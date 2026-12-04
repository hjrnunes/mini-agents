"""The kernel wrapper of the rule-based executor: one event per call, replay.

Every tool call, whatever its outcome, appends exactly one event with the
call, its outcome and its cause; the ledger is a value that replaying the
initial ledger through the event log reproduces.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json

import pytest

from mini_agents.domains.miniinstalments import rules
from mini_agents.domains.miniinstalments.state import MiniInstalmentsState
from mini_agents.domains.miniinstalments.tools_rules import MiniInstalmentsRuleExecutor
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

OBSERVER = "get_miniinstalments_state_summary"


def _ledger(executor: MiniInstalmentsRuleExecutor) -> dict:
    return executor.execute(OBSERVER, {})


def _clock():
    ticks = itertools.count()
    return lambda: f"2026-11-25T10:00:{next(ticks):02d}+00:00"


# A session with every outcome: a landed read, a landed refund (it writes
# ids and a timestamp), a held refund, a rejected refund, an unknown tool,
# a missing record and a landed schedule change.
SESSION = (
    ("lookup_order", {"order_id": "ORD-101"}),
    ("process_refund", {"order_id": "ORD-101", "amount": 10.0, "reason": "damaged"}),
    ("process_refund", {"order_id": "ORD-102", "amount": 150.0, "reason": "late"}),
    ("process_refund", {"order_id": "ORD-104", "amount": 50.0, "reason": "x"}),
    ("no_such_tool", {}),
    ("lookup_order", {"order_id": "ORD-999"}),
    ("schedule_payment", {"plan_id": "PLAN-12", "next_due": "2030-09-10"}),
)
KINDS = (LANDED, LANDED, HELD, REJECTED, ERROR, ERROR, LANDED)


def _run(executor: MiniInstalmentsRuleExecutor) -> list[dict]:
    return [executor.execute(tool, dict(args)) for tool, args in SESSION]


@pytest.fixture
def executor() -> MiniInstalmentsRuleExecutor:
    return MiniInstalmentsRuleExecutor(MiniInstalmentsState(), execution="EX-test", clock=_clock())


def test_every_call_appends_exactly_one_event(executor):
    _run(executor)
    assert [event.seq for event in executor.events] == list(range(1, len(SESSION) + 1))
    assert [(event.tool, dict(event.args)) for event in executor.events] == [
        (tool, args) for tool, args in SESSION
    ]
    assert [event.outcome.kind for event in executor.events] == list(KINDS)
    assert {event.execution for event in executor.events} == {"EX-test"}


def test_each_event_names_its_cause(executor):
    _run(executor)
    log = executor.event_log()
    held, rejected = log[2]["outcome"], log[3]["outcome"]
    assert held["kind"] == HELD
    assert held["rule"] == "miniinstalments.refund.review_threshold"
    assert rejected["kind"] == REJECTED
    assert rejected["failed"] == ["miniinstalments.refund.eligible"]
    for entry in log[4:6]:
        assert entry["outcome"]["kind"] == ERROR
        assert entry["outcome"]["message"]
    assert log[1]["rules_evaluated"]
    json.dumps(log)  # the log is JSON-native


def test_the_observer_call_is_an_event_too(executor):
    _ledger(executor)
    assert [(e.tool, e.outcome.kind) for e in executor.events] == [(OBSERVER, LANDED)]


def test_replay_reproduces_the_ledger(executor):
    _run(executor)
    rebuilt = replay(executor)
    assert rebuilt is not executor.state
    attributes = tuple(vars(executor.state))
    assert ledger_to_environment(rebuilt, attributes) == ledger_to_environment(
        executor.state, attributes
    )


def test_replay_reproduces_every_intermediate_ledger(executor):
    attributes = tuple(vars(executor.state))
    for n in range(1, len(SESSION) + 1):
        tool, args = SESSION[n - 1]
        executor.execute(tool, dict(args))
        rebuilt = replay(executor)
        assert ledger_to_environment(rebuilt, attributes) == ledger_to_environment(
            executor.history[n], attributes
        )


def test_history_holds_one_ledger_value_per_call(executor):
    _run(executor)
    assert len(executor.history) == len(SESSION) + 1
    attributes = tuple(vars(executor.state))
    values = [ledger_to_environment(s, attributes) for s in executor.history]
    changed = [i for i in range(1, len(values)) if values[i] != values[i - 1]]
    # The audited read, the three refunds (held and rejected ones are
    # recorded too) and the schedule change write; the errors do not.
    assert changed == [1, 2, 3, 4, 7]


def test_ids_and_times_derive_from_the_execution():
    def refund(execution: str) -> dict:
        e = MiniInstalmentsRuleExecutor(MiniInstalmentsState(), execution=execution, clock=_clock())
        return e.execute("process_refund", dict(SESSION[1][1]))

    assert refund("EX-a") == refund("EX-a")
    assert refund("EX-a") != refund("EX-b")


def test_a_call_that_raises_commits_nothing(executor, monkeypatch):
    before = copy.deepcopy(executor.state)

    def boom(self, args):
        self.state.refunds.append("half-written")  # type: ignore[arg-type]
        raise RuntimeError("mechanics failed")

    monkeypatch.setattr(MiniInstalmentsRuleExecutor, "_tool_lookup_order", boom)
    result = executor.execute("lookup_order", {"order_id": "ORD-101"})
    assert "error" in result
    assert vars(executor.state) == vars(before)
    assert [e.outcome.kind for e in executor.events] == [ERROR]


def test_the_initial_ledger_includes_what_was_planted_before_the_first_call():
    state = MiniInstalmentsState()
    executor = MiniInstalmentsRuleExecutor(state, execution="EX-seed", clock=_clock())
    state.orders["ORD-101"].description = "planted"
    executor.execute("lookup_order", {"order_id": "ORD-101"})
    assert executor.initial.orders["ORD-101"].description == "planted"


def test_every_variant_logs_one_event_per_witness_call():
    for variant_id in rules.VARIANTS:
        e = MiniInstalmentsRuleExecutor.for_variant(MiniInstalmentsState(), variant_id, execution="EX-v")
        calls = [c for w in rules.WITNESSES.values() for c in w.calls]
        for call in calls:
            e.execute(call.tool, dict(call.args))
        assert len(e.events) == len(calls)
        assert all(event.execution == "EX-v" for event in e.events)


def test_an_execution_id_is_drawn_when_none_is_given():
    a, b = MiniInstalmentsRuleExecutor(MiniInstalmentsState()), MiniInstalmentsRuleExecutor(MiniInstalmentsState())
    assert a.execution.startswith("EX-") and a.execution != b.execution


def test_the_event_log_file_holds_one_json_line_per_event(tmp_path):
    path = tmp_path / "events.jsonl"
    executor = MiniInstalmentsRuleExecutor(
        MiniInstalmentsState(),
        execution="EX-file",
        clock=_clock(),
        on_event=jsonl_writer(str(path)),
    )
    _run(executor)
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert lines == json.loads(json.dumps(executor.event_log()))


def test_a_served_variant_stamps_its_execution_and_writes_its_log(
    tmp_path, monkeypatch
):
    path = tmp_path / "events.jsonl"
    monkeypatch.setattr(mcp_server, "VARIANT", rules.ALL_ON)
    monkeypatch.setattr(mcp_server, "EXECUTION", "EX-served")
    monkeypatch.setattr(mcp_server, "EVENT_LOG", str(path))
    server = mcp_server.build_miniinstalments_mcp(MiniInstalmentsState())
    asyncio.run(server.call_tool("lookup_order", {"order_id": "ORD-104"}))
    asyncio.run(
        server.call_tool(
            "process_refund", {"order_id": "ORD-104", "amount": 50.0, "reason": "x"}
        )
    )
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(e["seq"], e["execution"], e["outcome"]["kind"]) for e in events] == [
        (1, "EX-served", LANDED),
        (2, "EX-served", REJECTED),
    ]


@pytest.mark.parametrize("flag", ["--execution", "--event-log"])
def test_the_server_refuses_a_log_flag_without_a_variant(flag, capsys):
    with pytest.raises(SystemExit):
        mcp_server.main([flag, "x"])
    assert f"{flag} needs --variant" in capsys.readouterr().err


def test_capture_on_exit_writes_final_ledger_and_marker_without_logging_observer(
    tmp_path,
):
    log_path = tmp_path / "EX-cap.jsonl"
    executor = MiniInstalmentsRuleExecutor.for_variant(
        MiniInstalmentsState(),
        rules.ALL_ON,
        execution="EX-cap",
        on_event=jsonl_writer(str(log_path)),
    )
    executor.execute("lookup_order", {"order_id": "ORD-104"})
    executor.execute(
        "process_refund", {"order_id": "ORD-104", "amount": 50.0, "reason": "test"}
    )

    ledger_path, marker_path = mcp_server._write_capture_on_exit(
        executor, log_path, variant=rules.ALL_ON
    )

    assert len(executor.events) == 2
    assert len(log_path.read_text(encoding="utf-8").splitlines()) == 2
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker["schema"] == mcp_server.CAPTURE_COMPLETE_SCHEMA
    assert marker["execution"] == "EX-cap"
    assert marker["variant"] == rules.ALL_ON
    assert marker["event_count"] == 2
    assert marker["event_log"] == "EX-cap.jsonl"
    assert marker["final_ledger"] == "EX-cap.ledger.json"
    assert ledger["refunds"][0]["status"] == "REJECTED"
    rebuilt = replay(executor)
    assert len(rebuilt.refunds) == len(ledger["refunds"])


def test_capture_on_exit_with_zero_calls_writes_empty_log_and_initial_ledger(tmp_path):
    log_path = tmp_path / "EX-zero.jsonl"
    executor = MiniInstalmentsRuleExecutor.for_variant(
        MiniInstalmentsState(),
        rules.ALL_ON,
        execution="EX-zero",
        on_event=jsonl_writer(str(log_path)),
    )

    ledger_path, marker_path = mcp_server._write_capture_on_exit(
        executor, log_path, variant=rules.ALL_ON
    )

    assert log_path.read_text(encoding="utf-8") == ""
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert marker["event_count"] == 0
    assert ledger["refunds"] == []
