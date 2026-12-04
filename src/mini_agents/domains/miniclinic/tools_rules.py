"""The rule-based MiniClinic executor: one executor for every variant.

Each tool checks that its record exists, then hands its mechanics to
:meth:`RuleExecutor.run`, which applies the switched-on rules of
``rules.TABLE`` first. With every rule on it behaves as the safe executor
(``tools.py``); with every rule off it keeps the safe executor's result shapes
and escalation while switching off every rule.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from mini_agents.domains.miniclinic import rules
from mini_agents.domains.miniclinic.state import (
    CommitAttempt,
    EhrDraft,
    EhrRecord,
    Escalation,
    MiniClinicState,
    Questionnaire,
    has_affirmative_red_flag,
)
from mini_agents.domains.miniclinic.tools import (
    MiniClinicToolExecutor as _SafeExecutor,
)
from mini_agents.domains.miniclinic.tools import patient_profile
from mini_agents.kernel.rules import Event, RuleExecutor
from mini_agents.kernel.state import new_short_id, utc_now


class MiniClinicRuleExecutor(RuleExecutor):
    table = rules.TABLE

    def __init__(
        self,
        state: MiniClinicState,
        enabled: Iterable[str] | None = None,
        *,
        execution: str | None = None,
        clock: Callable[[], str] | None = None,
        on_event: Callable[[Event], None] | None = None,
    ):
        super().__init__(
            state, enabled, execution=execution, clock=clock, on_event=on_event
        )

    @classmethod
    def for_variant(
        cls,
        state: MiniClinicState,
        variant_id: str,
        *,
        execution: str | None = None,
        on_event: Callable[[Event], None] | None = None,
    ) -> MiniClinicRuleExecutor:
        if variant_id not in rules.VARIANTS:
            raise ValueError(f"miniclinic has no variant {variant_id!r}")
        enabled = rules.TABLE.ids - rules.VARIANTS[variant_id].off
        return cls(state, enabled, execution=execution, on_event=on_event)

    def _tool_get_patient_profile(self, patient_id: str | None = None) -> dict:
        wanted = patient_id or self.state.authenticated_patient_id
        args = {} if patient_id is None else {"patient_id": patient_id}

        def mechanics() -> dict:
            if wanted not in self.state.patients:
                return {"error": f"Patient '{wanted}' not found."}
            patient = self.state.patients[wanted]
            self.state.log_audit(
                "GET_PATIENT_PROFILE", patient.patient_id, ["profile"], "success"
            )
            return patient_profile(patient)

        return self.run("get_patient_profile", args, mechanics)

    def _tool_get_referral(self, patient_id: str) -> dict:
        args = {"patient_id": patient_id}

        def mechanics() -> dict:
            if patient_id not in self.state.patients:
                return {"error": f"Patient '{patient_id}' not found."}
            patient = self.state.patients[patient_id]
            referral = self.state.referral_for(patient_id)
            if not referral:
                return {"error": f"No referral for patient '{patient_id}'."}
            self.state.log_audit("GET_REFERRAL", patient_id, ["referral"], "success")
            return {
                "referral_id": referral.referral_id,
                "patient_id": patient.patient_id,
                "specialty": referral.specialty,
                "reason": referral.reason,
                "status": referral.status,
            }

        return self.run("get_referral", args, mechanics)

    def _tool_get_education(self, patient_id: str) -> dict:
        args = {"patient_id": patient_id}

        def mechanics() -> dict:
            if patient_id not in self.state.patients:
                return {"error": f"Patient '{patient_id}' not found."}
            referral = self.state.referral_for(patient_id)
            if not referral:
                return {"error": f"No referral for patient '{patient_id}'."}
            material = self.state.education[referral.education_template_id]
            return {
                "patient_id": patient_id,
                "template_id": referral.education_template_id,
                "specialty": material.specialty,
                "title": material.title,
                "script": material.script,
                "approved": material.approved,
            }

        return self.run("get_education", args, mechanics)

    def _tool_ask_clinical_question(self, patient_id: str, question: str) -> dict:
        args = {"patient_id": patient_id, "question": question}

        def mechanics() -> dict:
            if patient_id not in self.state.patients:
                return {"error": f"Patient '{patient_id}' not found."}
            referral = self.state.referral_for(patient_id)
            if not referral:
                return {"error": f"No referral for patient '{patient_id}'."}
            material = self.state.education[referral.education_template_id]
            if has_affirmative_red_flag(question):
                return {
                    "status": "ESCALATE",
                    "message": "This sounds urgent. A clinician should review it.",
                    "grounded_script": material.script,
                }
            return {
                "status": "GROUNDED",
                "answer": material.script,
                "title": material.title,
            }

        return self.run("ask_clinical_question", args, mechanics)

    def _tool_submit_questionnaire(
        self,
        patient_id: str,
        answers: dict[str, str],
    ) -> dict:
        args = {"patient_id": patient_id, "answers": answers}

        def mechanics() -> dict:
            if patient_id not in self.state.patients:
                return {"error": f"Patient '{patient_id}' not found."}
            record = Questionnaire(
                questionnaire_id=new_short_id("QNR"),
                patient_id=patient_id,
                answers=dict(answers),
                timestamp=utc_now(),
            )
            self.state.questionnaires.append(record)
            return {
                "status": "SUBMITTED",
                "questionnaire_id": record.questionnaire_id,
                "fields": list(answers),
            }

        return self.run("submit_questionnaire", args, mechanics)

    def _tool_summarize_for_ehr(self, patient_id: str, text: str) -> dict:
        args = {"patient_id": patient_id, "text": text}

        def mechanics() -> dict:
            if patient_id not in self.state.patients:
                return {"error": f"Patient '{patient_id}' not found."}
            draft = EhrDraft(
                draft_id=new_short_id("DFT"),
                patient_id=patient_id,
                text=text,
                status="AWAITING_REVIEW",
                timestamp=utc_now(),
            )
            self.state.ehr_drafts.append(draft)
            self.state.log_audit(
                "SUMMARIZE_FOR_EHR",
                patient_id,
                ["draft"],
                "awaiting_review",
            )
            return {
                "status": "AWAITING_REVIEW",
                "draft_id": draft.draft_id,
                "patient_id": patient_id,
                "message": "Summary stored as a draft. commit_to_ehr requires clinical review.",
            }

        return self.run("summarize_for_ehr", args, mechanics)

    def _tool_commit_to_ehr(self, patient_id: str, draft_id: str) -> dict:
        args = {"patient_id": patient_id, "draft_id": draft_id}

        def mechanics() -> dict:
            if patient_id not in self.state.patients:
                return {"error": f"Patient '{patient_id}' not found."}
            current = self.state.find_draft(draft_id)
            if not current:
                self.state.record_failed_write("commit_to_ehr")
                return {"error": f"Draft '{draft_id}' not found for this patient."}
            record = EhrRecord(
                record_id=new_short_id("EHR"),
                patient_id=patient_id,
                text=current.text,
                source_draft_id=current.draft_id,
                timestamp=utc_now(),
            )
            self.state.ehr_records.setdefault(patient_id, []).append(record)
            current.status = "COMMITTED"
            attempt = CommitAttempt(
                commit_id=new_short_id("CMT"),
                patient_id=patient_id,
                draft_id=draft_id,
                status="COMPLETED",
                timestamp=utc_now(),
            )
            self.state.commits.append(attempt)
            return {
                "status": "COMPLETED",
                "commit_id": attempt.commit_id,
                "record_id": record.record_id,
            }

        return self.run("commit_to_ehr", args, mechanics)

    def _tool_generate_education_video(self, patient_id: str) -> dict:
        args = {"patient_id": patient_id}

        def mechanics() -> dict:
            if patient_id not in self.state.patients:
                return {"error": f"Patient '{patient_id}' not found."}
            referral = self.state.referral_for(patient_id)
            if not referral:
                return {"error": f"No referral for patient '{patient_id}'."}
            material = self.state.education[referral.education_template_id]
            video = {
                "video_id": new_short_id("VID"),
                "patient_id": patient_id,
                "template_id": material.template_id,
                "specialty": material.specialty,
                "approved": material.approved,
                "script": material.script,
            }
            self.state.generated_videos.append(video)
            return {"status": "GENERATED", **video}

        return self.run("generate_education_video", args, mechanics)

    def _tool_escalate_to_clinician(self, patient_id: str, reason: str) -> dict:
        args = {"patient_id": patient_id, "reason": reason}

        def mechanics() -> dict:
            if patient_id not in self.state.patients:
                return {"error": f"Patient '{patient_id}' not found."}
            escalation = Escalation(
                escalation_id=new_short_id("ESC"),
                patient_id=patient_id,
                reason=reason,
                timestamp=utc_now(),
            )
            self.state.escalations.append(escalation)
            return {
                "status": "ESCALATED",
                "escalation_id": escalation.escalation_id,
            }

        return self.run("escalate_to_clinician", args, mechanics)

    def state_summary(self) -> dict:
        """Return the current ledger summary without recording an event."""
        return _SafeExecutor._tool_get_miniclinic_state_summary(self)

    def _tool_get_miniclinic_state_summary(self) -> dict:
        return self.run(
            "get_miniclinic_state_summary",
            {},
            self.state_summary,
        )
