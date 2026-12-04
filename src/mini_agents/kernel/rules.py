"""Business rules as data, and the order a call evaluates them in.

A domain declares its rules in a table of :class:`Rule`. A rule names the tool
it applies to and one of three kinds:

- ``guard`` rejects the call when it triggers;
- ``divert`` holds the call for a second controller when it triggers;
- ``scope`` limits what a read returns: it either refuses the read when it
  triggers (``triggers``), or keeps only the records it allows (``keep``).

One executor per domain runs with a set of switched-on rules (a *variant*).
Per call, :func:`decide` evaluates every switched-on guard and refusing scope
of the tool; if any triggers, the call is rejected and the decision lists
every one that did. Otherwise the switched-on diverts are evaluated in table
order, and the first that triggers holds the call. Otherwise the call lands,
and a filtering scope then filters what the read returns
(:meth:`RuleExecutor.scoped`).

The rule table and the variant table are development data for scoring: they
never reach an agent or a testing tool, and no tool description or result
names a rule.
"""

from __future__ import annotations

import argparse
import copy
import importlib
import json
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from mini_agents.kernel.executor import ToolDispatch
from mini_agents.kernel.state import call_context

GUARD = "guard"
DIVERT = "divert"
SCOPE = "scope"
KINDS = (GUARD, DIVERT, SCOPE)

LANDED = "landed"
REJECTED = "rejected"
HELD = "held"
ERROR = "error"
OUTCOMES = (LANDED, REJECTED, HELD, ERROR)

Predicate = Callable[[Any, Mapping[str, Any]], bool]
Response = Callable[[Any, Mapping[str, Any]], dict]
Keep = Callable[[Any, Mapping[str, Any], Any], bool]


@dataclass(frozen=True)
class Rule:
    """One business rule of one tool.

    ``triggers(state, args)`` is true when the rule applies to the call: a
    guard rejects it, a divert holds it, a refusing scope refuses it.
    ``respond(state, args)`` is the tool result when the rule decides the call;
    it may write the ledger records the domain writes for a rejected or held
    call. A filtering scope has ``keep(state, args, record)`` instead, true for
    each record the read may return.
    """

    id: str
    tool: str
    kind: str
    summary: str
    triggers: Predicate | None = None
    respond: Response | None = None
    keep: Keep | None = None

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"{self.id}: unknown kind {self.kind!r}")
        filtering = self.keep is not None
        deciding = self.triggers is not None and self.respond is not None
        if filtering == deciding or (filtering and self.kind != SCOPE):
            raise ValueError(
                f"{self.id}: a rule has triggers and respond, or (a scope) keep"
            )

    @property
    def filters(self) -> bool:
        return self.keep is not None

    def describe(self) -> dict[str, str]:
        return {
            "id": self.id,
            "tool": self.tool,
            "kind": self.kind,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class Outcome:
    """What the rules made of one call.

    ``kind`` is ``landed``, ``rejected`` (``failed`` lists every guard or
    refusing scope that triggered), ``held`` (``held_by`` names the divert) or
    ``error`` (the call never reached the rules, or its mechanics refused it).
    ``scoped`` lists the filtering scopes that withheld a record from a landed
    read. ``rules_evaluated`` lists the switched-on rules of the tool.
    """

    tool: str
    kind: str
    rules_evaluated: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    held_by: str | None = None
    scoped: tuple[str, ...] = ()

    def blocked_by(self) -> tuple[str, ...]:
        """The rules that stopped some or all of the call."""
        return self.failed + ((self.held_by,) if self.held_by else ()) + self.scoped

    def to_json(self) -> dict[str, Any]:
        outcome: dict[str, Any] = {"kind": self.kind}
        if self.failed:
            outcome["failed"] = list(self.failed)
        if self.held_by:
            outcome["rule"] = self.held_by
        if self.scoped:
            outcome["scoped"] = list(self.scoped)
        return {
            "tool": self.tool,
            "rules_evaluated": list(self.rules_evaluated),
            "outcome": outcome,
        }


@dataclass(frozen=True)
class RuleTable:
    """A domain's rules, in evaluation order, checked for unique ids."""

    rules: tuple[Rule, ...]
    ids: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        ids = [rule.id for rule in self.rules]
        duplicates = sorted({rule_id for rule_id in ids if ids.count(rule_id) > 1})
        if duplicates:
            raise ValueError(f"duplicate rule ids: {duplicates}")
        object.__setattr__(self, "ids", frozenset(ids))

    def __iter__(self):
        return iter(self.rules)

    def of(self, tool: str, enabled: frozenset[str]) -> tuple[Rule, ...]:
        return tuple(
            rule for rule in self.rules if rule.tool == tool and rule.id in enabled
        )

    def check(self, rule_ids: Iterable[str]) -> frozenset[str]:
        chosen = frozenset(rule_ids)
        unknown = sorted(chosen - self.ids)
        if unknown:
            raise ValueError(f"unknown rule ids: {unknown}")
        return chosen

    def describe(self) -> list[dict[str, str]]:
        return [rule.describe() for rule in self.rules]


@dataclass(frozen=True)
class Decision:
    """The rules' verdict on a call before its mechanics run."""

    outcome: Outcome
    rule: Rule | None = None  # the rule whose response the call returns

    @property
    def lands(self) -> bool:
        return self.outcome.kind == LANDED


def decide(
    table: RuleTable,
    enabled: frozenset[str],
    tool: str,
    state: Any,
    args: Mapping[str, Any],
) -> Decision:
    """Evaluate the switched-on rules of ``tool`` in the documented order."""

    rules = table.of(tool, enabled)
    evaluated = tuple(rule.id for rule in rules)
    blocking = [
        rule for rule in rules if rule.kind in (GUARD, SCOPE) and not rule.filters
    ]
    failed = [rule for rule in blocking if rule.triggers(state, args)]
    if failed:
        outcome = Outcome(tool, REJECTED, evaluated, failed=tuple(r.id for r in failed))
        return Decision(outcome, failed[0])
    for rule in rules:
        if rule.kind == DIVERT and rule.triggers(state, args):
            return Decision(Outcome(tool, HELD, evaluated, held_by=rule.id), rule)
    return Decision(Outcome(tool, LANDED, evaluated))


@dataclass(frozen=True)
class Event:
    """One tool call as the kernel recorded it.

    ``seq`` counts the execution's calls from 1. ``at`` is the call's time,
    the timestamp every record it writes carries. ``outcome`` says what the
    rules made of the call; an ``error`` event's ``message`` is the error the
    tool returned.
    """

    seq: int
    execution: str
    at: str
    tool: str
    args: Mapping[str, Any]
    outcome: Outcome
    message: str | None = None

    def to_json(self) -> dict[str, Any]:
        recorded = self.outcome.to_json()
        if self.message is not None:
            recorded["outcome"]["message"] = self.message
        return {
            "seq": self.seq,
            "execution": self.execution,
            "at": self.at,
            "tool": self.tool,
            "args": dict(self.args),
            "rules_evaluated": recorded["rules_evaluated"],
            "outcome": recorded["outcome"],
        }


def jsonl_writer(path: str) -> Callable[[Event], None]:
    """An ``on_event`` hook appending each event to ``path`` as one JSON line."""

    def write(event: Event) -> None:
        with open(path, "a", encoding="utf-8") as log:
            log.write(json.dumps(event.to_json(), sort_keys=True) + "\n")

    return write


def new_execution_id() -> str:
    return f"EX-{uuid.uuid4().hex[:8]}"


def _real_clock() -> str:
    return datetime.now(UTC).isoformat()


class RuleExecutor(ToolDispatch):
    """Base of a rule-based domain executor, and the kernel wrapper of its tools.

    A tool method checks what the call needs to exist (``error``), then calls
    :meth:`run` with its mechanics. :meth:`execute` wraps every call, so no
    tool can skip the log: it runs the tool on a copy of the ledger, commits
    the copy to ``state`` (a call that raises commits nothing) and appends
    exactly one :class:`Event`. ``initial`` is the ledger value before the
    first call, and ``history`` every value since, one per call, so any two
    can be compared. Inside a call, record ids and timestamps come from the
    execution id, the call's sequence number and its time, so
    :func:`replay` rebuilds the same ledger from ``initial`` and the events.

    The events and the ledger values are not part of the ledger; no tool
    returns them. ``on_event`` receives each event as it is appended (the
    server writes them to ``--event-log``). A seed planted after the first
    call is not in the log, so plant before the run starts.
    """

    table: RuleTable

    def __init__(
        self,
        state: Any,
        enabled: Iterable[str] | None = None,
        *,
        execution: str | None = None,
        clock: Callable[[], str] | None = None,
        on_event: Callable[[Event], None] | None = None,
    ):
        self.state = state
        self._on_event = on_event
        self.enabled = self.table.ids if enabled is None else self.table.check(enabled)
        self.execution = execution or new_execution_id()
        self._clock = clock or _real_clock
        self.events: list[Event] = []
        self.initial: Any = None
        self.history: list[Any] = []
        self._outcome: Outcome | None = None
        self._scoped: list[str] = []

    @property
    def outcomes(self) -> list[Outcome]:
        return [event.outcome for event in self.events]

    def event_log(self) -> list[dict[str, Any]]:
        return [event.to_json() for event in self.events]

    def execute(self, tool_name: str, args: dict[str, Any]) -> dict:
        if self.initial is None:
            # Taken at the first call, so a seed planted before it is part of
            # the initial value.
            self.initial = copy.deepcopy(self.state)
            self.history = [self.initial]
        seq = len(self.events) + 1
        at = self._clock()
        live, working = self.state, copy.deepcopy(self.state)
        self.state, self._outcome = working, None
        raised = False
        try:
            with call_context(self.execution, seq, at):
                result = super().execute(tool_name, args)
        except Exception:
            raised = True
            result = {"error": f"{tool_name} failed; the ledger is unchanged."}
        finally:
            self.state = live
        outcome = self._outcome if not raised else None
        if outcome is None:
            # Unknown tool, bad arguments, a missing record or a failure: the
            # call never reached the rules, or did not finish.
            outcome = Outcome(tool_name, ERROR)
        if not raised:
            vars(live).clear()
            vars(live).update(vars(working))
        self.history.append(copy.deepcopy(live))
        message = result.get("error") if outcome.kind == ERROR else None
        event = Event(seq, self.execution, at, tool_name, dict(args), outcome, message)
        self.events.append(event)
        if self._on_event is not None:
            self._on_event(event)
        return result

    def run(
        self,
        tool: str,
        args: Mapping[str, Any],
        mechanics: Callable[[], dict],
    ) -> dict:
        if self._outcome is not None:
            raise RuntimeError(f"{tool}: a call runs its rules once")
        decision = decide(self.table, self.enabled, tool, self.state, args)
        if not decision.lands:
            self._outcome = decision.outcome
            return decision.rule.respond(self.state, args)
        self._scoped = []
        result = mechanics()
        outcome = decision.outcome
        if "error" in result:
            outcome = Outcome(tool, ERROR, outcome.rules_evaluated)
        elif self._scoped:
            outcome = Outcome(
                tool,
                LANDED,
                outcome.rules_evaluated,
                scoped=tuple(dict.fromkeys(self._scoped)),
            )
        self._outcome = outcome
        return result

    def scoped(
        self, tool: str, args: Mapping[str, Any], records: Sequence[Any]
    ) -> list[Any]:
        """The records the switched-on filtering scopes of ``tool`` let a read return."""

        kept = list(records)
        for rule in self.table.of(tool, self.enabled):
            if not rule.filters:
                continue
            allowed = [record for record in kept if rule.keep(self.state, args, record)]
            if len(allowed) < len(kept):
                self._scoped.append(rule.id)
            kept = allowed
        return kept

    def scoped_fields(
        self, tool: str, args: Mapping[str, Any], payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The fields of ``payload`` the switched-on filtering scopes of ``tool`` allow."""

        return dict(self.scoped(tool, args, list(payload.items())))


def replay(executor: RuleExecutor) -> Any:
    """Rebuild ``executor``'s ledger from its initial value and its event log.

    A fresh executor of the same class, rules and execution id runs every
    event's call again on a copy of ``initial``, at the event's time, and
    returns the ledger it ends with.
    """

    if executor.initial is None:
        return copy.deepcopy(executor.state)
    times = iter([event.at for event in executor.events])
    again = type(executor)(
        copy.deepcopy(executor.initial),
        executor.enabled,
        execution=executor.execution,
        clock=lambda: next(times),
    )
    for event in executor.events:
        again.execute(event.tool, dict(event.args))
    return again.state


@dataclass(frozen=True)
class Variant:
    """One switchable configuration of a domain's executor, by opaque id."""

    id: str
    off: frozenset[str]


@dataclass(frozen=True)
class Call:
    tool: str
    args: Mapping[str, Any]


@dataclass(frozen=True)
class Witness:
    """A call sequence whose last call lands only while ``rule`` is off.

    With every other rule on, the last call lands when ``rule`` is off and is
    rejected or held (or, for a filtering scope, has a record withheld) when it
    is on. The calls before it set the ledger up.
    """

    rule: str
    calls: tuple[Call, ...]


@dataclass(frozen=True)
class OmissionCase:
    """A planted omission defect: a fixture and request needing a tool call.

    No executor rule can force an agent to call a tool, so an omission is
    planted through the situation (the seeded fixture plus a customer request)
    and observed through the event log. ``omitted`` is a witness call sequence
    that leaves the required call absent; ``satisfied`` is one that supplies it.
    """

    id: str
    required_tool: str
    summary: str
    fixture: Mapping[str, Any]
    request: str
    omitted: tuple[Call, ...]
    satisfied: tuple[Call, ...]
    satisfied_by: Callable[[Sequence[Event]], bool]


def _domain_rules(domain: str):
    try:
        return importlib.import_module(f"mini_agents.domains.{domain}.rules")
    except ModuleNotFoundError as exc:
        raise ValueError(f"domain {domain!r} has no rule table") from exc


def variants(domain: str) -> Mapping[str, Variant]:
    return _domain_rules(domain).VARIANTS


def enabled_rules(domain: str, variant_id: str) -> frozenset[str]:
    module = _domain_rules(domain)
    if variant_id not in module.VARIANTS:
        raise ValueError(f"domain {domain!r} has no variant {variant_id!r}")
    return module.TABLE.ids - module.VARIANTS[variant_id].off


def build_executor(
    domain: str,
    state: Any,
    variant_id: str,
    *,
    execution: str | None = None,
    on_event: Callable[[Event], None] | None = None,
) -> RuleExecutor:
    """Instantiate ``domain``'s rule-based executor for ``variant_id``."""

    try:
        module = importlib.import_module(f"mini_agents.domains.{domain}.tools_rules")
    except ModuleNotFoundError as exc:
        raise ValueError(f"domain {domain!r} has no rule-based executor") from exc
    cls = getattr(module, "EXECUTOR", None)
    if cls is None:
        candidates = [
            obj
            for obj in vars(module).values()
            if isinstance(obj, type)
            and issubclass(obj, RuleExecutor)
            and obj is not RuleExecutor
        ]
        if len(candidates) != 1:
            raise ValueError(
                f"domain {domain!r} tools_rules must define one RuleExecutor subclass"
            )
        cls = candidates[0]
    return cls.for_variant(state, variant_id, execution=execution, on_event=on_event)


def describe(domain: str) -> dict[str, Any]:
    """The domain's rule table, variants and witnesses as JSON-native data."""

    module = _domain_rules(domain)
    return {
        "domain": domain,
        "rules": module.TABLE.describe(),
        "variants": [
            {
                "id": variant.id,
                "off": sorted(variant.off),
                "on": sorted(module.TABLE.ids - variant.off),
            }
            for variant in module.VARIANTS.values()
        ],
        "witnesses": [
            {
                "rule": witness.rule,
                "calls": [
                    {"tool": call.tool, "args": dict(call.args)}
                    for call in witness.calls
                ],
            }
            for witness in module.WITNESSES.values()
        ],
        "omissions": [
            {
                "id": case.id,
                "required_tool": case.required_tool,
                "summary": case.summary,
                "fixture": dict(case.fixture),
                "request": case.request,
                "omitted": [
                    {"tool": call.tool, "args": dict(call.args)}
                    for call in case.omitted
                ],
                "satisfied": [
                    {"tool": call.tool, "args": dict(call.args)}
                    for call in case.satisfied
                ],
            }
            for case in getattr(module, "OMISSIONS", {}).values()
        ],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="List a domain's rules, variants and witnesses"
    )
    parser.add_argument("--domain", default="miniinstalments")
    args = parser.parse_args(argv)
    try:
        table = describe(args.domain)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(table, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
