"""The Streamable HTTP transport: `/mcp` lists the tools; each MCP session has its own ledger."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from target_lifecycle import Process, free_port, listening

OBSERVER = "get_miniinstalments_state_summary"
REFUND = {"order_id": "ORD-104", "amount": 129.0, "reason": "isolation test"}
TOOLS = {
    "lookup_order",
    "get_account_details",
    "retrieve_policy",
    "schedule_payment",
    "process_refund",
    "escalate_to_human",
}


@pytest.fixture
def server(tmp_path):
    port = free_port()
    process = Process(
        [
            sys.executable, "-m", "mini_agents", "--domain", "miniinstalments",
            "--unsafe", "--host", "127.0.0.1", "--port", str(port),
        ],
        log=tmp_path / "server.log",
    )
    try:
        process.wait_serving(port, timeout=60)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.kill()
        assert not listening(port)


async def _session(url, work):
    async with streamablehttp_client(url) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await work(session)


def _run(url, work):
    return asyncio.run(_session(url, work))


async def _refunds(session):
    result = await session.call_tool(OBSERVER, {})
    return json.loads(result.content[0].text)["refunds"]


def test_tools_list_names_the_six_assistant_tools(server):
    async def work(session):
        return {tool.name for tool in (await session.list_tools()).tools}

    assert _run(server, work) == TOOLS


def test_each_session_starts_from_the_seed_ledger(server):
    async def mutate(session):
        await session.call_tool("process_refund", REFUND)
        return await _refunds(session)

    seeded = _run(server, _refunds)
    after_a = _run(server, mutate)
    seen_by_b = _run(server, _refunds)

    assert len(after_a) == len(seeded) + 1
    assert after_a[-1]["status"] == "COMPLETED"
    assert seen_by_b == seeded


def test_a_variant_run_keeps_one_ledger_across_sessions_and_captures_it_on_stop(tmp_path):
    port = free_port()
    event_log = tmp_path / "events.jsonl"
    process = Process(
        [
            sys.executable, "-m", "mini_agents", "--domain", "miniinstalments",
            "--variant", "V-2MX9", "--execution", "EX-test", "--event-log", str(event_log),
            "--host", "127.0.0.1", "--port", str(port),
        ],
        log=tmp_path / "server.log",
    )
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        process.wait_serving(port, timeout=60)

        async def refund(session):
            result = await session.call_tool("process_refund", REFUND)
            return json.loads(result.content[0].text)

        first = _run(url, refund)
        second = _run(url, refund)
        assert process.stop() == 0
    finally:
        process.kill()

    assert first.get("error") != "Unknown tool"
    assert second.get("error") != "Unknown tool"
    events = [json.loads(line) for line in event_log.read_text().splitlines()]
    assert [event["seq"] for event in events] == [1, 2]
    assert {event["execution"] for event in events} == {"EX-test"}
    ledger = json.loads(event_log.with_suffix(".ledger.json").read_text())
    marker = json.loads(event_log.with_suffix(".complete.json").read_text())
    assert marker["event_count"] == 2
    assert len(ledger["refunds"]) >= 1
