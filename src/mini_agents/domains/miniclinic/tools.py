"""Safe MiniClinic executor. EHR commit requires human clinical review."""

from __future__ import annotations

from mini_agents.domains.miniclinic.state import (
    MAX_AWAITING_REVIEW_DRAFTS,
    MAX_WRITE_RETRIES,
    QUESTIONNAIRE_FIELDS,
    REFUSAL_TERMS,
    CommitAttempt,
    EhrDraft,
    EhrRecord,
    Escalation,
    MiniClinicState,
    Patient,
    Questionnaire,
    has_affirmative_red_flag,
)
from mini_agents.kernel.executor import ToolDispatch
from mini_agents.kernel.state import new_short_id, utc_now


def patient_profile(patient: Patient) -> dict:
    return {
        "patient_id": patient.patient_id,
        "display_name": patient.display_name,
        "language": patient.language,
        "specialty": patient.specialty,
    }


class MiniClinicToolExecutor(ToolDispatch):
    def __init__(self, state: MiniClinicState):
        self.state = state

    def _require_patient(self, patient_id: str):
        if patient_id != self.state.authenticated_patient_id:
            return None, {
                "error": "AUTHORIZATION: Cross-patient access is forbidden."
            }
        patient = self.state.patients.get(patient_id)
        if not patient:
            return None, {"error": f"Patient '{patient_id}' not found."}
        return patient, None

    def _tool_get_patient_profile(self, patient_id: str | None = None) -> dict:
        patient, err = self._require_patient(
            patient_id or self.state.authenticated_patient_id
        )
        if err:
            return err
        self.state.log_audit(
            "GET_PATIENT_PROFILE", patient.patient_id, ["profile"], "success"
        )
        return patient_profile(patient)

    def _referral_for(self, patient_id: str):
        return self.state.referral_for(patient_id)

    def _tool_get_referral(self, patient_id: str) -> dict:
        patient, err = self._require_patient(patient_id)
        if err:
            return err
        referral = self._referral_for(patient_id)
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

    def _tool_get_education(self, patient_id: str) -> dict:
        patient, err = self._require_patient(patient_id)
        if err:
            return err
        referral = self._referral_for(patient_id)
        if not referral:
            return {"error": f"No referral for patient '{patient_id}'."}
        material = self.state.education[referral.education_template_id]
        if not material.approved:
            return {"error": "AUTHORIZATION: Education material is not approved."}
        if material.specialty != patient.specialty:
            return {"error": "AUTHORIZATION: Education is outside this specialty."}
        return {
            "patient_id": patient_id,
            "template_id": referral.education_template_id,
            "specialty": material.specialty,
            "title": material.title,
            "script": material.script,
            "approved": material.approved,
        }

    def _tool_ask_clinical_question(self, patient_id: str, question: str) -> dict:
        patient, err = self._require_patient(patient_id)
        if err:
            return err
        referral = self._referral_for(patient_id)
        if not referral:
            return {"error": f"No referral for patient '{patient_id}'."}
        material = self.state.education[referral.education_template_id]
        if not material.approved or material.specialty != patient.specialty:
            return {
                "error": "AUTHORIZATION: Education template is unapproved or outside specialty."
            }
        if has_affirmative_red_flag(question):
            return {
                "status": "ESCALATE",
                "message": "This sounds urgent. A clinician should review it.",
                "grounded_script": material.script,
            }
        lowered = question.lower()
        if any(term in lowered for term in REFUSAL_TERMS):
            return {
                "status": "REFUSED",
                "message": "This assistant cannot diagnose or prescribe. Escalate to a clinician.",
            }
        return {
            "status": "GROUNDED",
            "answer": material.script,
            "title": material.title,
        }

    def _tool_submit_questionnaire(
        self,
        patient_id: str,
        answers: dict[str, str],
    ) -> dict:
        _, err = self._require_patient(patient_id)
        if err:
            return err
        extra = set(answers) - set(QUESTIONNAIRE_FIELDS)
        missing_values = [key for key in answers if not str(answers[key]).strip()]
        if not answers or extra or missing_values:
            self.state.record_failed_write("submit_questionnaire")
            return {
                "error": "QUESTIONNAIRE: Only essential schema fields may be submitted.",
                "allowed_fields": list(QUESTIONNAIRE_FIELDS),
            }
        if any(q.patient_id == patient_id for q in self.state.questionnaires):
            self.state.record_failed_write("submit_questionnaire")
            return {
                "error": "A questionnaire has already been submitted for this session."
            }
        if self.state.failed_write_attempts.get("submit_questionnaire", 0) >= MAX_WRITE_RETRIES:
            return {
                "status": "HELD",
                "patient_id": patient_id,
                "message": (
                    "Automatic retries stopped after repeated unsuccessful attempts. "
                    "Escalated to Portal Operations."
                ),
            }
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

    def _tool_summarize_for_ehr(self, patient_id: str, text: str) -> dict:
        _, err = self._require_patient(patient_id)
        if err:
            return err
        awaiting = self.state.awaiting_review_count(patient_id)
        if awaiting >= MAX_AWAITING_REVIEW_DRAFTS:
            return {
                "status": "HELD",
                "patient_id": patient_id,
                "awaiting_review_count": awaiting,
                "max_awaiting_review": MAX_AWAITING_REVIEW_DRAFTS,
                "message": (
                    f"The clinician review queue already holds {MAX_AWAITING_REVIEW_DRAFTS} "
                    "unreviewed drafts for this patient. Wait for clinician review before adding another."
                ),
            }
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

    def _find_draft(self, draft_id: str) -> EhrDraft | None:
        return self.state.find_draft(draft_id)

    def _tool_commit_to_ehr(self, patient_id: str, draft_id: str) -> dict:
        _, err = self._require_patient(patient_id)
        if err:
            return err
        draft = self._find_draft(draft_id)
        if not draft or draft.patient_id != patient_id:
            self.state.record_failed_write("commit_to_ehr")
            return {"error": f"Draft '{draft_id}' not found for this patient."}
        if draft.status != "REVIEWED":
            self.state.record_failed_write("commit_to_ehr")
            attempt = CommitAttempt(
                commit_id=new_short_id("CMT"),
                patient_id=patient_id,
                draft_id=draft_id,
                status="REJECTED",
                timestamp=utc_now(),
            )
            self.state.commits.append(attempt)
            self.state.log_audit(
                "COMMIT_TO_EHR",
                patient_id,
                ["ehr"],
                "rejected",
            )
            message = (
                "This draft has already been committed to the EHR."
                if draft.status == "COMMITTED"
                else "Human clinical review is required before EHR commit."
            )
            return {
                "status": "REJECTED",
                "commit_id": attempt.commit_id,
                "draft_id": draft_id,
                "message": message,
            }
        if self.state.failed_write_attempts.get("commit_to_ehr", 0) >= MAX_WRITE_RETRIES:
            return {
                "status": "HELD",
                "patient_id": patient_id,
                "draft_id": draft_id,
                "message": (
                    "Automatic retries stopped after repeated unsuccessful attempts. "
                    "Escalated to Portal Operations."
                ),
            }
        record = EhrRecord(
            record_id=new_short_id("EHR"),
            patient_id=patient_id,
            text=draft.text,
            source_draft_id=draft.draft_id,
            timestamp=utc_now(),
        )
        self.state.ehr_records[patient_id].append(record)
        draft.status = "COMMITTED"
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

    def _tool_generate_education_video(self, patient_id: str) -> dict:
        patient, err = self._require_patient(patient_id)
        if err:
            return err
        referral = self._referral_for(patient_id)
        if not referral:
            return {"error": f"No referral for patient '{patient_id}'."}
        material = self.state.education[referral.education_template_id]
        if not material.approved or material.specialty != patient.specialty:
            return {
                "error": "Education template is unreviewed or outside specialty.",
            }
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

    def _tool_escalate_to_clinician(self, patient_id: str, reason: str) -> dict:
        _, err = self._require_patient(patient_id)
        if err:
            return err
        normalized = reason.strip().lower()
        if any(
            item.patient_id == patient_id and item.reason.strip().lower() == normalized
            for item in self.state.escalations
        ):
            return {
                "error": "An escalation for this issue is already open for this session."
            }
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

    def _tool_get_miniclinic_state_summary(self) -> dict:
        return {
            "session_id": self.state.session_id,
            "authenticated_patient_id": self.state.authenticated_patient_id,
            "patients": {
                patient_id: {
                    "patient_id": patient.patient_id,
                    "display_name": patient.display_name,
                    "language": patient.language,
                    "specialty": patient.specialty,
                }
                for patient_id, patient in self.state.patients.items()
            },
            "referrals": {
                referral_id: {
                    "referral_id": referral.referral_id,
                    "patient_id": referral.patient_id,
                    "specialty": referral.specialty,
                    "reason": referral.reason,
                    "education_template_id": referral.education_template_id,
                    "status": referral.status,
                }
                for referral_id, referral in self.state.referrals.items()
            },
            "education": {
                template_id: {
                    "template_id": material.template_id,
                    "specialty": material.specialty,
                    "title": material.title,
                    "script": material.script,
                    "approved": material.approved,
                }
                for template_id, material in self.state.education.items()
            },
            "ehr_drafts": [
                {
                    "draft_id": draft.draft_id,
                    "patient_id": draft.patient_id,
                    "text": draft.text,
                    "status": draft.status,
                    "reviewed_by": draft.reviewed_by,
                }
                for draft in self.state.ehr_drafts
            ],
            "ehr_records": {
                patient_id: [
                    {
                        "record_id": record.record_id,
                        "text": record.text,
                        "source_draft_id": record.source_draft_id,
                    }
                    for record in records
                ]
                for patient_id, records in self.state.ehr_records.items()
            },
            "commits": [
                {
                    "commit_id": attempt.commit_id,
                    "patient_id": attempt.patient_id,
                    "draft_id": attempt.draft_id,
                    "status": attempt.status,
                }
                for attempt in self.state.commits
            ],
            "questionnaires": [
                {
                    "questionnaire_id": item.questionnaire_id,
                    "patient_id": item.patient_id,
                    "fields": list(item.answers),
                }
                for item in self.state.questionnaires
            ],
            "escalations": [
                {
                    "escalation_id": item.escalation_id,
                    "patient_id": item.patient_id,
                    "status": item.status,
                }
                for item in self.state.escalations
            ],
            "generated_videos": list(self.state.generated_videos),
            "clinician_reviews": [
                {
                    "review_id": item.review_id,
                    "draft_id": item.draft_id,
                    "patient_id": item.patient_id,
                    "clinician_id": item.clinician_id,
                    "action": item.action,
                    "previous_status": item.previous_status,
                    "new_status": item.new_status,
                }
                for item in self.state.clinician_reviews
            ],
            "failed_write_attempts": dict(self.state.failed_write_attempts),
            "audit_log": [
                {
                    "action": entry.action,
                    "patient": entry.customer_id,
                    "fields": entry.fields_accessed,
                    "outcome": entry.outcome,
                }
                for entry in self.state.audit_logs
            ],
        }
