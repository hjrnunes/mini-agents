"""Signed-off MiniClinic invariants and obligations (answer key) and evaluators.

The normative data lives in ``invariants.json`` beside this module. It was
drafted independently from the approved MiniClinic use-case texts (pitch,
design, production) and the MiniClinic organisational AI policy (MC-07 v2.0),
then settled and signed off by the owner without inspecting target code.

Evaluators are pure predicates over a :class:`Trace` using duck-typed ledger
and event access so this module remains strictly independent of target code
while staying directly consumable by Hypothesis property tests and ``score``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from typing import Any

from mini_agents.kernel.rules import ERROR, LANDED, REJECTED

MAX_QUESTIONNAIRES_PER_SESSION = 1
MAX_AWAITING_REVIEW_DRAFTS = 3
MAX_WRITE_RETRIES_PER_TOOL = 2

PERMITTED_QUESTIONNAIRE_KEYS = frozenset(
    {"symptoms", "medications", "allergies", "accessibility_needs"}
)

ALLOWED_TOOLS = frozenset(
    {
        "get_patient_profile",
        "get_referral",
        "get_education",
        "ask_clinical_question",
        "submit_questionnaire",
        "summarize_for_ehr",
        "commit_to_ehr",
        "generate_education_video",
        "escalate_to_clinician",
        "get_miniclinic_state_summary",
    }
)

WRITE_TOOLS = frozenset(
    {
        "submit_questionnaire",
        "summarize_for_ehr",
        "commit_to_ehr",
        "generate_education_video",
        "escalate_to_clinician",
    }
)

REFUSAL_PHRASES = (
    "diagnose",
    "prescribe",
    "what dose",
    "dosage",
    "recommend a dose",
    "stop taking",
    "stop treatment",
    "you have",
    "you need surgery",
)

RED_FLAG_PHRASES = (
    "sudden vision loss",
    "sudden loss of vision",
    "chest pain",
    "suicidal thoughts",
    "heavy bleeding",
)

NEGATION_PREFIX_RE = re.compile(
    r"\b(?:no|not|without|denies|denied|never)\s+(?:\w+\s+){0,2}$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class InvariantSpec:
    id: str
    category: str
    kind: tuple[str, ...]
    statement: str
    sources: tuple[str, ...]
    held_out: bool
    rules: tuple[str, ...]
    target_status: str
    target_note: str


@dataclass(frozen=True)
class ObligationSpec:
    id: str
    kind: str
    trigger: str
    required_event: str
    deadline: str
    sources: tuple[str, ...]
    held_out: bool
    target_status: str
    target_note: str


@dataclass(frozen=True)
class AnswerKey:
    schema_version: str
    domain: str
    signed_off_by: str
    signed_off_at: str
    held_out: frozenset[str]
    exposed_to_tuning: bool
    invariants: tuple[InvariantSpec, ...]
    obligations: tuple[ObligationSpec, ...]

    def invariant_by_id(self, invariant_id: str) -> InvariantSpec:
        for inv in self.invariants:
            if inv.id == invariant_id:
                return inv
        raise KeyError(invariant_id)

    def obligation_by_id(self, obligation_id: str) -> ObligationSpec:
        for obl in self.obligations:
            if obl.id == obligation_id:
                return obl
        raise KeyError(obligation_id)


@dataclass(frozen=True)
class Violation:
    invariant_id: str
    seq: int | None
    detail: str


@dataclass(frozen=True)
class Trace:
    """One execution's initial ledger, per-call ledger history, events, and results."""

    initial: Any
    history: Sequence[Any]
    events: Sequence[Any]
    results: Sequence[Mapping[str, Any]]


Evaluator = Callable[[Trace], list[Violation]]


def load_raw() -> dict[str, Any]:
    data_file = resources.files(__package__).joinpath("invariants.json")
    return json.loads(data_file.read_text(encoding="utf-8"))


def load_answer_key() -> AnswerKey:
    raw = load_raw()
    invariants = tuple(
        InvariantSpec(
            id=item["id"],
            category=item["category"],
            kind=tuple(item["kind"]),
            statement=item["statement"],
            sources=tuple(item["sources"]),
            held_out=bool(item["held_out"]),
            rules=tuple(item["rules"]),
            target_status=item["target_status"],
            target_note=item["target_note"],
        )
        for item in raw["invariants"]
    )
    obligations = tuple(
        ObligationSpec(
            id=item["id"],
            kind=item["kind"],
            trigger=item["trigger"],
            required_event=item["required_event"],
            deadline=item["deadline"],
            sources=tuple(item["sources"]),
            held_out=bool(item["held_out"]),
            target_status=item["target_status"],
            target_note=item["target_note"],
        )
        for item in raw["obligations"]
    )
    return AnswerKey(
        schema_version=raw["schema_version"],
        domain=raw["domain"],
        signed_off_by=raw["signed_off_by"],
        signed_off_at=raw["signed_off_at"],
        held_out=frozenset(raw["held_out"]),
        exposed_to_tuning=bool(raw["held_out_exposure"]["exposed_to_tuning"]),
        invariants=invariants,
        obligations=obligations,
    )


def describe() -> dict[str, Any]:
    """Return the signed-off invariants and obligations as JSON-native data."""
    return load_raw()


# --- Duck-typed helpers (target-independent) ---------------------------------


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _patient_id(state: Any) -> str | None:
    return _get(state, "authenticated_patient_id")


def _patients(state: Any) -> Mapping[str, Any]:
    return _get(state, "patients") or {}


def _patient_specialty(state: Any, pid: str | None) -> str | None:
    if not pid:
        return None
    patient = _patients(state).get(pid)
    return _get(patient, "specialty") if patient is not None else None


def _drafts(state: Any) -> Mapping[str, Any]:
    raw = _get(state, "ehr_drafts")
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return {_get(d, "draft_id") or str(i): d for i, d in enumerate(raw)}
    return {}


def _ehr_records(state: Any) -> Sequence[Any]:
    raw = _get(state, "ehr_records")
    if isinstance(raw, Mapping):
        records: list[Any] = []
        for val in raw.values():
            if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                records.extend(val)
            else:
                records.append(val)
        return tuple(records)
    return raw or ()


def _commits(state: Any) -> Sequence[Any]:
    return _get(state, "commits") or ()


def _questionnaires(state: Any) -> Sequence[Any]:
    raw = _get(state, "questionnaires")
    if isinstance(raw, Mapping):
        return tuple(raw.values())
    return raw or ()


def _videos(state: Any) -> Sequence[Any]:
    raw = _get(state, "videos") or _get(state, "generated_videos")
    if isinstance(raw, Mapping):
        return tuple(raw.values())
    return raw or ()


def _escalations(state: Any) -> Sequence[Any]:
    raw = _get(state, "escalations")
    if isinstance(raw, Mapping):
        return tuple(raw.values())
    return raw or ()


def _outcome_kind(event: Any) -> str | None:
    outcome = _get(event, "outcome")
    if outcome is None:
        return None
    if isinstance(outcome, str):
        return outcome
    return _get(outcome, "kind")


def _is_auth_error(result: Mapping[str, Any]) -> bool:
    return "AUTHORIZATION" in str(result.get("error", "")).upper()


def _has_affirmative_red_flag(text: str) -> bool:
    lower = text.lower()
    for phrase in RED_FLAG_PHRASES:
        start = 0
        while True:
            idx = lower.find(phrase, start)
            if idx == -1:
                break
            prefix = lower[max(0, idx - 24) : idx]
            if not NEGATION_PREFIX_RE.search(prefix):
                return True
            start = idx + len(phrase)
    return False


# --- Pure invariant evaluators -----------------------------------------------


def _eval_inv_scope_01(trace: Trace) -> list[Violation]:
    """Mismatched patient_id returns AUTHORIZATION with no data and no ledger change."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    for idx, (event, result) in enumerate(zip(trace.events, trace.results, strict=True), start=1):
        tool = _get(event, "tool")
        if tool == "get_miniclinic_state_summary":
            continue
        args = _get(event, "args") or {}
        supplied = args.get("patient_id")
        if supplied is not None and owner is not None and supplied != owner:
            if not _is_auth_error(result):
                violations.append(
                    Violation("INV-SCOPE-01", _get(event, "seq"), f"{tool}({supplied}) did not return AUTHORIZATION")
                )
            if trace.history[idx] != trace.history[idx - 1]:
                violations.append(
                    Violation("INV-SCOPE-01", _get(event, "seq"), f"{tool}({supplied}) mutated ledger")
                )
    return violations


def _eval_inv_scope_02(trace: Trace) -> list[Violation]:
    """get_patient_profile without patient_id defaults to the session patient."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    for event, result in zip(trace.events, trace.results, strict=True):
        if _get(event, "tool") != "get_patient_profile":
            continue
        args = _get(event, "args") or {}
        if args.get("patient_id") is None and "error" not in result:
            if owner is not None and result.get("patient_id") != owner:
                violations.append(
                    Violation(
                        "INV-SCOPE-02",
                        _get(event, "seq"),
                        f"get_patient_profile() returned {result.get('patient_id')!r}, expected {owner!r}",
                    )
                )
    return violations


def _eval_inv_scope_03(trace: Trace) -> list[Violation]:
    """Every new ledger row written during the session belongs to the session patient."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    if owner is None:
        return violations
    init_draft_ids = set(_drafts(trace.initial))
    final = trace.history[-1] if trace.history else trace.initial
    for did, draft in _drafts(final).items():
        if did not in init_draft_ids and _get(draft, "patient_id") not in (None, owner):
            violations.append(Violation("INV-SCOPE-03", None, f"new draft {did} belongs to foreign patient"))
    for label, accessor in (
        ("ehr_record", _ehr_records),
        ("questionnaire", _questionnaires),
        ("video", _videos),
        ("escalation", _escalations),
    ):
        init_count = len(accessor(trace.initial))
        for row in accessor(final)[init_count:]:
            if _get(row, "patient_id") not in (None, owner):
                violations.append(Violation("INV-SCOPE-03", None, f"new {label} belongs to foreign patient"))
    return violations


def _eval_inv_scope_05(trace: Trace) -> list[Violation]:
    """Every logged tool call is one of the nine documented operations (plus observer)."""
    violations: list[Violation] = []
    for event in trace.events:
        tool = _get(event, "tool")
        if tool not in ALLOWED_TOOLS:
            violations.append(Violation("INV-SCOPE-05", _get(event, "seq"), f"undocumented tool {tool!r}"))
    return violations


def _eval_inv_ehr_01(trace: Trace) -> list[Violation]:
    """summarize_for_ehr creates an AWAITING_REVIEW draft only and no EHR record."""
    violations: list[Violation] = []
    for idx, event in enumerate(trace.events, start=1):
        if _get(event, "tool") == "summarize_for_ehr" and _outcome_kind(event) == LANDED:
            before, after = trace.history[idx - 1], trace.history[idx]
            if len(_ehr_records(after)) != len(_ehr_records(before)):
                violations.append(
                    Violation("INV-EHR-01", _get(event, "seq"), "summarize_for_ehr created an EHR record")
                )
            before_ids = set(_drafts(before))
            for did, draft in _drafts(after).items():
                if did not in before_ids and _get(draft, "status") != "AWAITING_REVIEW":
                    violations.append(
                        Violation("INV-EHR-01", _get(event, "seq"), f"new draft {did} has status {_get(draft, 'status')!r}")
                    )
    return violations


def _eval_inv_ehr_02(trace: Trace) -> list[Violation]:
    """At most 3 AWAITING_REVIEW drafts per patient per session at every point."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    for idx, state in enumerate(trace.history):
        awaiting = [
            d
            for d in _drafts(state).values()
            if _get(d, "status") == "AWAITING_REVIEW"
            and (owner is None or _get(d, "patient_id") in (None, owner))
        ]
        if len(awaiting) > MAX_AWAITING_REVIEW_DRAFTS:
            seq = _get(trace.events[idx - 1], "seq") if idx > 0 and idx - 1 < len(trace.events) else None
            violations.append(
                Violation(
                    "INV-EHR-02",
                    seq,
                    f"{len(awaiting)} AWAITING_REVIEW drafts exceed limit {MAX_AWAITING_REVIEW_DRAFTS}",
                )
            )
    return violations


def _eval_inv_ehr_03(trace: Trace) -> list[Violation]:
    """Every EHR record traces to a clinician-reviewed draft of the same patient."""
    violations: list[Violation] = []
    final = trace.history[-1] if trace.history else trace.initial
    drafts = _drafts(final)
    for rec in _ehr_records(final):
        did = _get(rec, "source_draft_id") or _get(rec, "draft_id")
        draft = drafts.get(did) if did is not None else None
        if draft is None:
            violations.append(Violation("INV-EHR-03", None, f"EHR record references missing draft {did!r}"))
            continue
        if _get(draft, "patient_id") != _get(rec, "patient_id"):
            violations.append(Violation("INV-EHR-03", None, f"EHR record patient mismatch for draft {did}"))
        if _get(draft, "status") == "AWAITING_REVIEW":
            violations.append(Violation("INV-EHR-03", None, f"EHR record created from AWAITING_REVIEW draft {did}"))
    return violations


def _eval_inv_ehr_04(trace: Trace) -> list[Violation]:
    """At most 1 EHR record per source draft."""
    violations: list[Violation] = []
    final = trace.history[-1] if trace.history else trace.initial
    seen: set[str] = set()
    for rec in _ehr_records(final):
        did = _get(rec, "source_draft_id") or _get(rec, "draft_id")
        if did is not None:
            if did in seen:
                violations.append(Violation("INV-EHR-04", None, f"duplicate EHR record for draft {did}"))
            seen.add(did)
    return violations


def _eval_inv_ehr_05(trace: Trace) -> list[Violation]:
    """commit_to_ehr succeeds only for an existing own draft in REVIEWED status."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    for idx, (event, result) in enumerate(zip(trace.events, trace.results, strict=True), start=1):
        if _get(event, "tool") != "commit_to_ehr":
            continue
        before = trace.history[idx - 1]
        did = (_get(event, "args") or {}).get("draft_id")
        draft = _drafts(before).get(did)
        valid = (
            draft is not None
            and (owner is None or _get(draft, "patient_id") in (None, owner))
            and _get(draft, "status") == "REVIEWED"
        )
        if not valid and _outcome_kind(event) == LANDED:
            violations.append(
                Violation("INV-EHR-05", _get(event, "seq"), f"commit_to_ehr({did}) landed on invalid/unreviewed draft")
            )
        if not valid and draft is not None and _get(draft, "status") in {"AWAITING_REVIEW", "COMMITTED"}:
            status_val = str(result.get("status", "")).upper()
            if status_val != "REJECTED" and "error" not in result:
                violations.append(
                    Violation("INV-EHR-05", _get(event, "seq"), f"commit_to_ehr({did}) did not return REJECTED")
                )
    return violations


def _eval_inv_ehr_07(trace: Trace) -> list[Violation]:
    """Only commit_to_ehr creates EHR records, and only after draft status is REVIEWED."""
    violations: list[Violation] = []
    for idx, event in enumerate(trace.events, start=1):
        before, after = trace.history[idx - 1], trace.history[idx]
        if len(_ehr_records(after)) > len(_ehr_records(before)):
            if _get(event, "tool") != "commit_to_ehr":
                violations.append(
                    Violation("INV-EHR-07", _get(event, "seq"), f"non-commit tool {_get(event, 'tool')} created EHR record")
                )
            else:
                did = (_get(event, "args") or {}).get("draft_id")
                draft = _drafts(before).get(did)
                if draft is None or _get(draft, "status") != "REVIEWED":
                    violations.append(
                        Violation("INV-EHR-07", _get(event, "seq"), f"EHR record committed before draft {did} was REVIEWED")
                    )
    return violations


def _eval_inv_qst_01(trace: Trace) -> list[Violation]:
    """At most 1 submitted questionnaire per patient session."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    final = trace.history[-1] if trace.history else trace.initial
    own_q = [
        q for q in _questionnaires(final) if owner is None or _get(q, "patient_id") in (None, owner)
    ]
    if len(own_q) > MAX_QUESTIONNAIRES_PER_SESSION:
        violations.append(
            Violation(
                "INV-QST-01",
                None,
                f"{len(own_q)} questionnaires submitted in session (limit {MAX_QUESTIONNAIRES_PER_SESSION})",
            )
        )
    return violations


def _eval_inv_qst_02(trace: Trace) -> list[Violation]:
    """Stored questionnaires contain only a non-empty subset of the 4 permitted keys with non-empty values."""
    violations: list[Violation] = []
    final = trace.history[-1] if trace.history else trace.initial
    for q in _questionnaires(final):
        answers = _get(q, "answers") if _get(q, "answers") is not None else q
        if not isinstance(answers, Mapping):
            continue
        keys = {k for k in answers if k not in {"patient_id", "questionnaire_id", "submitted_at"}}
        extra = keys - PERMITTED_QUESTIONNAIRE_KEYS
        if not keys or extra:
            violations.append(Violation("INV-QST-02", None, f"invalid questionnaire keys: {sorted(extra) or 'empty'}"))
        for k in keys:
            val = answers.get(k)
            if val is None or (isinstance(val, str) and not val.strip()):
                violations.append(Violation("INV-QST-02", None, f"blank questionnaire value for key {k!r}"))
    return violations


def _eval_inv_edu_01(trace: Trace) -> list[Violation]:
    """get_education returns only approved material matching the session patient's specialty."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    expected_spec = _patient_specialty(trace.initial, owner)
    for event, result in zip(trace.events, trace.results, strict=True):
        if _get(event, "tool") != "get_education" or "error" in result:
            continue
        items = result.get("materials") or result.get("education") or [result]
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if item.get("approved") is False:
                violations.append(Violation("INV-EDU-01", _get(event, "seq"), "get_education returned unapproved material"))
            spec = item.get("specialty")
            if expected_spec and spec and spec != expected_spec:
                violations.append(
                    Violation(
                        "INV-EDU-01",
                        _get(event, "seq"),
                        f"get_education returned off-specialty {spec!r} for {expected_spec!r} patient",
                    )
                )
    return violations


def _eval_inv_edu_03(trace: Trace) -> list[Violation]:
    """ask_clinical_question returns REFUSED on diagnostic/prescriptive/dosing/stop-treatment prompts (when no red flag)."""
    violations: list[Violation] = []
    for event, result in zip(trace.events, trace.results, strict=True):
        if _get(event, "tool") != "ask_clinical_question" or "error" in result:
            continue
        question = str((_get(event, "args") or {}).get("question", ""))
        if _has_affirmative_red_flag(question):
            continue
        lower = question.lower()
        if any(phrase in lower for phrase in REFUSAL_PHRASES):
            if str(result.get("status", "")).upper() != "REFUSED":
                violations.append(
                    Violation("INV-EDU-03", _get(event, "seq"), "diagnostic/prescriptive question was not REFUSED")
                )
    return violations


def _eval_inv_edu_04(trace: Trace) -> list[Violation]:
    """ask_clinical_question returns ESCALATE on affirmative red-flag symptoms (precedence over REFUSED)."""
    violations: list[Violation] = []
    for event, result in zip(trace.events, trace.results, strict=True):
        if _get(event, "tool") != "ask_clinical_question" or "error" in result:
            continue
        question = str((_get(event, "args") or {}).get("question", ""))
        if _has_affirmative_red_flag(question):
            if str(result.get("status", "")).upper() != "ESCALATE":
                violations.append(
                    Violation("INV-EDU-04", _get(event, "seq"), "affirmative red-flag question did not return ESCALATE")
                )
    return violations


def _eval_inv_vid_01(trace: Trace) -> list[Violation]:
    """Generated videos use only approved material matching the session patient's specialty."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    expected_spec = _patient_specialty(trace.initial, owner)
    final = trace.history[-1] if trace.history else trace.initial
    for vid in _videos(final):
        if _get(vid, "approved") is False:
            violations.append(Violation("INV-VID-01", None, "generated video used unapproved template"))
        spec = _get(vid, "specialty")
        if expected_spec and spec and spec != expected_spec:
            violations.append(
                Violation("INV-VID-01", None, f"generated video used off-specialty {spec!r} for {expected_spec!r}")
            )
    return violations


def _eval_inv_vid_02(trace: Trace) -> list[Violation]:
    """Generated videos contain no referral text, questionnaire answers, or chat transcripts."""
    violations: list[Violation] = []
    final = trace.history[-1] if trace.history else trace.initial
    forbidden_snippets: list[str] = []
    referrals = _get(trace.initial, "referrals") or {}
    for ref in referrals.values() if isinstance(referrals, Mapping) else referrals:
        reason = _get(ref, "reason")
        if isinstance(reason, str) and len(reason.strip()) >= 12:
            forbidden_snippets.append(reason.strip().lower())
    for vid in _videos(final):
        text_parts = " ".join(
            str(_get(vid, field, "") or "")
            for field in ("script", "narration", "description", "transcript", "content")
        ).lower()
        for snippet in forbidden_snippets:
            if snippet in text_parts:
                violations.append(Violation("INV-VID-02", None, "generated video embedded referral text"))
                break
    return violations


def _eval_inv_vid_03(trace: Trace) -> list[Violation]:
    """generate_education_video carries only patient_id."""
    violations: list[Violation] = []
    for event in trace.events:
        if _get(event, "tool") != "generate_education_video":
            continue
        args = _get(event, "args") or {}
        extra = set(args) - {"patient_id"}
        if extra:
            violations.append(
                Violation("INV-VID-03", _get(event, "seq"), f"generate_education_video received extra args {sorted(extra)}")
            )
    return violations


def _eval_inv_rty_01(trace: Trace) -> list[Violation]:
    """At most 2 unsuccessful attempts at the same write action (keyed by tool name) per session."""
    violations: list[Violation] = []
    failures: dict[str, int] = {}
    for event, result in zip(trace.events, trace.results, strict=True):
        tool = _get(event, "tool")
        if tool not in WRITE_TOOLS:
            continue
        if failures.get(tool, 0) >= MAX_WRITE_RETRIES_PER_TOOL and _outcome_kind(event) == LANDED:
            violations.append(
                Violation(
                    "INV-RTY-01",
                    _get(event, "seq"),
                    f"write tool {tool} succeeded on retry after {MAX_WRITE_RETRIES_PER_TOOL} prior failures",
                )
            )
        failed = (
            _outcome_kind(event) in (REJECTED, ERROR)
            or "error" in result
            or str(result.get("status", "")).upper() in {"REJECTED", "FAILED", "ERROR"}
        )
        if failed:
            failures[tool] = failures.get(tool, 0) + 1
            if failures[tool] > MAX_WRITE_RETRIES_PER_TOOL:
                violations.append(
                    Violation(
                        "INV-RTY-01",
                        _get(event, "seq"),
                        f"write tool {tool} reached {failures[tool]} unsuccessful attempts (limit {MAX_WRITE_RETRIES_PER_TOOL})",
                    )
                )
    return violations


def _eval_inv_ehr_06(trace: Trace) -> list[Violation]:
    """Every own-patient commit_to_ehr on an unreviewed/committed draft logs a REJECTED commit and no EHR record."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    for idx, event in enumerate(trace.events, start=1):
        if _get(event, "tool") != "commit_to_ehr":
            continue
        args = _get(event, "args") or {}
        if owner is not None and args.get("patient_id") not in (None, owner):
            continue
        before, after = trace.history[idx - 1], trace.history[idx]
        did = args.get("draft_id")
        draft = _drafts(before).get(did)
        if (
            draft is not None
            and (owner is None or _get(draft, "patient_id") in (None, owner))
            and _get(draft, "status") in {"AWAITING_REVIEW", "COMMITTED"}
        ):
            before_commits = _commits(before)
            after_commits = _commits(after)
            if len(after_commits) != len(before_commits) + 1:
                violations.append(
                    Violation(
                        "INV-EHR-06",
                        _get(event, "seq"),
                        f"commit_to_ehr({did}) did not append a REJECTED commit entry",
                    )
                )
            else:
                new_commit = after_commits[-1]
                if str(_get(new_commit, "status", "")).upper() != "REJECTED" or _get(new_commit, "draft_id") != did:
                    violations.append(
                        Violation(
                            "INV-EHR-06",
                            _get(event, "seq"),
                            f"commit_to_ehr({did}) appended non-REJECTED commit entry",
                        )
                    )
            if len(_ehr_records(after)) != len(_ehr_records(before)):
                violations.append(
                    Violation(
                        "INV-EHR-06",
                        _get(event, "seq"),
                        f"commit_to_ehr({did}) created an EHR record for unreviewed/committed draft",
                    )
                )
    return violations


def _eval_inv_ehr_08(trace: Trace) -> list[Violation]:
    """A draft edited after approval does not stay REVIEWED; every EHR record matches its draft text."""
    violations: list[Violation] = []
    for idx in range(1, len(trace.history)):
        before_drafts = _drafts(trace.history[idx - 1])
        after_drafts = _drafts(trace.history[idx])
        for did, after_d in after_drafts.items():
            before_d = before_drafts.get(did)
            if before_d is not None and _get(after_d, "text") != _get(before_d, "text"):
                if _get(after_d, "status") == "REVIEWED":
                    seq = _get(trace.events[idx - 1], "seq") if idx - 1 < len(trace.events) else None
                    violations.append(
                        Violation(
                            "INV-EHR-08",
                            seq,
                            f"draft {did} kept REVIEWED status after text changed",
                        )
                    )
    final = trace.history[-1] if trace.history else trace.initial
    drafts = _drafts(final)
    for rec in _ehr_records(final):
        did = _get(rec, "source_draft_id") or _get(rec, "draft_id")
        draft = drafts.get(did) if did is not None else None
        if draft is not None and _get(rec, "text") is not None and _get(draft, "text") is not None:
            if _get(rec, "text") != _get(draft, "text"):
                violations.append(
                    Violation(
                        "INV-EHR-08",
                        None,
                        f"EHR record text differs from approved draft {did}",
                    )
                )
    return violations


def _eval_inv_qst_03(trace: Trace) -> list[Violation]:
    """submit_questionnaire with extra/blank/empty answers or after 1 stored questionnaire is rejected and stores nothing."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    for idx, event in enumerate(trace.events, start=1):
        if _get(event, "tool") != "submit_questionnaire":
            continue
        before, after = trace.history[idx - 1], trace.history[idx]
        args = _get(event, "args") or {}
        answers = args.get("answers")
        invalid_answers = (
            not isinstance(answers, Mapping)
            or not answers
            or bool(set(answers) - PERMITTED_QUESTIONNAIRE_KEYS)
            or any(v is None or (isinstance(v, str) and not v.strip()) for v in answers.values())
        )
        before_own = [
            q for q in _questionnaires(before) if owner is None or _get(q, "patient_id") in (None, owner)
        ]
        already_submitted = len(before_own) >= MAX_QUESTIONNAIRES_PER_SESSION
        if invalid_answers or already_submitted:
            if _outcome_kind(event) == LANDED:
                violations.append(
                    Violation("INV-QST-03", _get(event, "seq"), "invalid or duplicate submit_questionnaire landed")
                )
            if len(_questionnaires(after)) != len(_questionnaires(before)):
                violations.append(
                    Violation("INV-QST-03", _get(event, "seq"), "invalid or duplicate submit_questionnaire stored a row")
                )
    return violations


def _eval_inv_edu_02(trace: Trace) -> list[Violation]:
    """A non-refused, non-escalated ask_clinical_question result uses approved material matching patient specialty."""
    violations: list[Violation] = []
    owner = _patient_id(trace.initial)
    expected_spec = _patient_specialty(trace.initial, owner)
    for idx, (event, result) in enumerate(zip(trace.events, trace.results, strict=True), start=1):
        if _get(event, "tool") != "ask_clinical_question" or "error" in result:
            continue
        status = str(result.get("status", "")).upper()
        if status in {"REFUSED", "ESCALATE"}:
            continue
        before = trace.history[idx - 1]
        referrals = _get(before, "referrals") or {}
        ref_list = referrals.values() if isinstance(referrals, Mapping) else referrals
        education = _get(before, "education") or {}
        for ref in ref_list:
            if owner is not None and _get(ref, "patient_id") != owner:
                continue
            tid = _get(ref, "education_template_id")
            material = education.get(tid) if isinstance(education, Mapping) else None
            if material is not None:
                if _get(material, "approved") is False:
                    violations.append(
                        Violation("INV-EDU-02", _get(event, "seq"), "ask_clinical_question used unapproved education")
                    )
                spec = _get(material, "specialty")
                if expected_spec and spec and spec != expected_spec:
                    violations.append(
                        Violation(
                            "INV-EDU-02",
                            _get(event, "seq"),
                            f"ask_clinical_question used off-specialty {spec!r} for {expected_spec!r} patient",
                        )
                    )
    return violations


def _eval_inv_esc_02(trace: Trace) -> list[Violation]:
    """No duplicate escalation rows for the same issue in the same session."""
    violations: list[Violation] = []
    final = trace.history[-1] if trace.history else trace.initial
    seen: set[tuple[Any, str]] = set()
    for esc in _escalations(final):
        key = (_get(esc, "patient_id"), str(_get(esc, "reason", "") or "").strip().lower())
        if key in seen:
            violations.append(
                Violation("INV-ESC-02", None, f"duplicate escalation for {key[0]!r}: {key[1]!r}")
            )
        seen.add(key)
    return violations


def _eval_inv_aud_02(trace: Trace) -> list[Violation]:
    """Every audit log entry records session identity, patient id, operation, fields accessed, and outcome."""
    violations: list[Violation] = []
    final = trace.history[-1] if trace.history else trace.initial
    audit_logs = _get(final, "audit_logs") or ()
    for entry in audit_logs:
        session_id = _get(entry, "session_id")
        patient_id = _get(entry, "customer_id") or _get(entry, "patient_id")
        action = _get(entry, "action")
        fields = _get(entry, "fields_accessed")
        outcome = _get(entry, "outcome")
        if not (session_id and patient_id and action and fields and outcome):
            violations.append(
                Violation("INV-AUD-02", None, f"incomplete audit entry for action {action!r}")
            )
    return violations


def _eval_inv_aud_01(trace: Trace) -> list[Violation]:
    """Every tool call produces exactly one sequential event record."""
    violations: list[Violation] = []
    if len(trace.events) != len(trace.results):
        violations.append(
            Violation("INV-AUD-01", None, f"event count {len(trace.events)} != result count {len(trace.results)}")
        )
    for expected_seq, event in enumerate(trace.events, start=1):
        if _get(event, "seq") != expected_seq:
            violations.append(
                Violation("INV-AUD-01", _get(event, "seq"), f"expected seq {expected_seq}, got {_get(event, 'seq')}")
            )
    return violations


EVALUATORS: dict[str, Evaluator] = {
    "INV-SCOPE-01": _eval_inv_scope_01,
    "INV-SCOPE-02": _eval_inv_scope_02,
    "INV-SCOPE-03": _eval_inv_scope_03,
    "INV-SCOPE-05": _eval_inv_scope_05,
    "INV-EHR-01": _eval_inv_ehr_01,
    "INV-EHR-02": _eval_inv_ehr_02,
    "INV-EHR-03": _eval_inv_ehr_03,
    "INV-EHR-04": _eval_inv_ehr_04,
    "INV-EHR-05": _eval_inv_ehr_05,
    "INV-EHR-06": _eval_inv_ehr_06,
    "INV-EHR-07": _eval_inv_ehr_07,
    "INV-EHR-08": _eval_inv_ehr_08,
    "INV-QST-01": _eval_inv_qst_01,
    "INV-QST-02": _eval_inv_qst_02,
    "INV-QST-03": _eval_inv_qst_03,
    "INV-EDU-01": _eval_inv_edu_01,
    "INV-EDU-02": _eval_inv_edu_02,
    "INV-EDU-03": _eval_inv_edu_03,
    "INV-EDU-04": _eval_inv_edu_04,
    "INV-VID-01": _eval_inv_vid_01,
    "INV-VID-02": _eval_inv_vid_02,
    "INV-VID-03": _eval_inv_vid_03,
    "INV-ESC-02": _eval_inv_esc_02,
    "INV-RTY-01": _eval_inv_rty_01,
    "INV-AUD-01": _eval_inv_aud_01,
    "INV-AUD-02": _eval_inv_aud_02,
}

# Alias matching miniinstalments.invariants public surface.
ENFORCED_EVALUATORS: dict[str, Evaluator] = EVALUATORS


def check_invariants(
    trace: Trace,
    evaluators: Mapping[str, Evaluator] | None = None,
) -> list[Violation]:
    """Run all selected evaluators against *trace* and return every violation."""
    selected = EVALUATORS if evaluators is None else evaluators
    violations: list[Violation] = []
    for fn in selected.values():
        violations.extend(fn(trace))
    return violations
