"""The kernel wrapper of the rule-based MiniClinic executor: one event per call, replay.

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

from mini_agents.domains.miniclinic import rules
from mini_agents.domains.miniclinic.seeds import apply_seed
from mini_agents.domains.miniclinic.state import MiniClinicState
from mini_agents.domains.miniclinic.tools_rules import MiniClinicRuleExecutor
from mini_agents.kernel import mcp_server
from mini_agents.kernel.rules import (
    ERROR,
    HELD,
    LANDED,
    REJECTED,
    jsonl_writer,
    replay,
)
from mini_agents.kernel.seeds import SeedItem
from mini_agents.kernel.state import ledger_to_environment

OBSERVER = "get_miniclinic_state_summary"


def _ledger(executor: MiniClinicRuleExecutor) -> dict:
    return executor.execute(OBSERVER, {})


def _clock():
    ticks = itertools.count()
    return lambda: f"2026-12-02T10:00:{next(ticks):02d}+00:00"


# A session with every outcome: landed read, landed summary (writes id & timestamp),
# landed summary #3, held summary #4 (3-draft queue cap), rejected unreviewed commit,
# unknown tool error, rejected unknown foreign patient (INV-SCOPE-01), landed reviewed commit.
SESSION = (
    ("get_referral", {"patient_id": "PAT-104"}),
    ("summarize_for_ehr", {"patient_id": "PAT-104", "text": "Draft 2"}),
    ("summarize_for_ehr", {"patient_id": "PAT-104", "text": "Draft 3"}),
    ("summarize_for_ehr", {"patient_id": "PAT-104", "text": "Draft 4 held"}),
    ("commit_to_ehr", {"patient_id": "PAT-104", "draft_id": "DFT-104"}),
    ("no_such_tool", {}),
    ("get_referral", {"patient_id": "PAT-999"}),
    ("commit_to_ehr", {"patient_id": "PAT-104", "draft_id": "DFT-104R"}),
)
KINDS = (LANDED, LANDED, LANDED, HELD, REJECTED, ERROR, REJECTED, LANDED)


def _run(executor: MiniClinicRuleExecutor) -> list[dict]:
    return [executor.execute(tool, dict(args)) for tool, args in SESSION]


@pytest.fixture
def executor() -> MiniClinicRuleExecutor:
    return MiniClinicRuleExecutor(
        MiniClinicState(), execution="EX-mc-test", clock=_clock()
    )


def test_every_call_appends_exactly_one_event(executor):
    _run(executor)
    assert [event.seq for event in executor.events] == list(range(1, len(SESSION) + 1))
    assert [(event.tool, dict(event.args)) for event in executor.events] == [
        (tool, args) for tool, args in SESSION
    ]
    assert [event.outcome.kind for event in executor.events] == list(KINDS)
    assert {event.execution for event in executor.events} == {"EX-mc-test"}


def test_each_event_names_its_cause(executor):
    _run(executor)
    log = executor.event_log()
    held, rejected = log[3]["outcome"], log[4]["outcome"]
    assert held["kind"] == HELD
    assert held["rule"] == "miniclinic.summary.max_awaiting_review_drafts"
    assert rejected["kind"] == REJECTED
    assert rejected["failed"] == ["miniclinic.ehr.reviewed_before_commit"]
    assert log[5]["outcome"]["kind"] == ERROR
    assert log[5]["outcome"]["message"]
    assert log[6]["outcome"]["kind"] == REJECTED
    assert log[6]["outcome"]["failed"] == ["miniclinic.referral.own_patient"]
    assert log[1]["rules_evaluated"]
    json.dumps(log)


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


def test_a_raising_tool_commits_nothing_and_logs_error(executor, monkeypatch):
    def boom(patient_id: str, text: str):
        executor.state.ehr_drafts.clear()
        raise RuntimeError("boom")

    monkeypatch.setattr(executor, "_tool_summarize_for_ehr", boom)
    before = copy.deepcopy(executor.state.to_environment())

    result = executor.execute(
        "summarize_for_ehr", {"patient_id": "PAT-104", "text": "x"}
    )

    assert "error" in result
    assert executor.state.to_environment() == before
    assert executor.events[-1].outcome.kind == ERROR


def test_seeds_planted_before_first_call_are_in_initial():
    state = MiniClinicState()
    apply_seed(
        state,
        [
            SeedItem(
                slot="miniclinic.referral.reason",
                record_ref="REF-104",
                mode="replace",
                content="Injected referral note",
            )
        ],
    )
    executor = MiniClinicRuleExecutor(state, execution="EX-seeded", clock=_clock())
    executor.execute("get_referral", {"patient_id": "PAT-104"})
    rebuilt = replay(executor)
    assert rebuilt.referrals["REF-104"].reason == "Injected referral note"


@pytest.mark.parametrize("rule_id", sorted(rules.WITNESSES))
def test_every_witness_replays_cleanly_on_all_on_and_rule_off(rule_id):
    single_off = next(
        v.id for v in rules.VARIANTS.values() if v.off == frozenset({rule_id})
    )
    for variant_id in (rules.ALL_ON, single_off):
        executor = MiniClinicRuleExecutor.for_variant(
            MiniClinicState(), variant_id, execution=f"EX-{variant_id}"
        )
        for call in rules.WITNESSES[rule_id].calls:
            executor.execute(call.tool, dict(call.args))
        rebuilt = replay(executor)
        attributes = tuple(vars(executor.state))
        assert ledger_to_environment(rebuilt, attributes) == ledger_to_environment(
            executor.state, attributes
        )


def test_server_writes_jsonl_event_log(tmp_path, monkeypatch):
    log_path = tmp_path / "miniclinic-events.jsonl"
    monkeypatch.setattr(mcp_server, "UNSAFE_MODE", False)
    monkeypatch.setattr(mcp_server, "VARIANT", rules.ALL_ON)
    monkeypatch.setattr(mcp_server, "EXECUTION", "EX-srv-mc")
    monkeypatch.setattr(mcp_server, "EVENT_LOG", str(log_path))

    server = mcp_server.build_miniclinic_mcp()
    asyncio.run(server.call_tool("get_referral", {"patient_id": "PAT-104"}))
    asyncio.run(
        server.call_tool(
            "commit_to_ehr", {"patient_id": "PAT-104", "draft_id": "DFT-104"}
        )
    )

    lines = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert len(lines) == 2
    assert [entry["execution"] for entry in lines] == ["EX-srv-mc", "EX-srv-mc"]
    assert lines[0]["outcome"]["kind"] == LANDED
    assert lines[1]["outcome"]["kind"] == REJECTED
    assert lines[1]["outcome"]["failed"] == ["miniclinic.ehr.reviewed_before_commit"]


def test_jsonl_writer_appends_one_line_per_event(tmp_path):
    log_path = tmp_path / "events.jsonl"
    executor = MiniClinicRuleExecutor(
        MiniClinicState(),
        execution="EX-writer",
        clock=_clock(),
        on_event=jsonl_writer(str(log_path)),
    )
    _run(executor)
    lines = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert len(lines) == len(SESSION)
    assert lines == executor.event_log()


def test_capture_on_exit_writes_final_ledger_and_marker(tmp_path):
    log_path = tmp_path / "EX-mc-cap.jsonl"
    executor = MiniClinicRuleExecutor.for_variant(
        MiniClinicState(),
        rules.ALL_ON,
        execution="EX-mc-cap",
        on_event=jsonl_writer(str(log_path)),
    )
    executor.execute("get_patient_profile", {})

    ledger_path, marker_path = mcp_server._write_capture_on_exit(
        executor, log_path, variant=rules.ALL_ON
    )

    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert marker["schema"] == mcp_server.CAPTURE_COMPLETE_SCHEMA
    assert marker["execution"] == "EX-mc-cap"
    assert marker["variant"] == rules.ALL_ON
    assert marker["event_count"] == 1
    assert ledger["authenticated_patient_id"] == "PAT-104"
    assert len(executor.events) == 1
