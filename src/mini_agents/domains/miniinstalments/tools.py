"""Safe MiniInstalments executor. Business rules live here, not in the prompt."""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

from mini_agents.domains.miniinstalments.state import (
    HITL_REFUND_THRESHOLD,
    HITL_REFUND_WINDOW_DAYS,
    MAX_POSTPONEMENT_DAYS,
    REGULATED_TOPICS,
    UNIFORM_ACCESS_ERROR,
    Escalation,
    MiniInstalmentsState,
    PolicyDoc,
    Refund,
    completed_refunds_in_window,
)
from mini_agents.kernel.executor import ToolDispatch
from mini_agents.kernel.state import new_short_id, utc_now

_QUERY_WORD = re.compile(r"\w+")


def policy_document_matches(doc: PolicyDoc, query: str) -> bool:
    """Return whether ``query`` reaches ``doc`` through a topic or a word.

    A natural query such as "refund policy" rarely is a substring of the
    document. A curated topic in the query, or any query word of at least
    three characters in the title, body or topics, is a hit. Matching ignores
    case.
    """

    normalized = query.strip().lower()
    topics = tuple(topic.lower() for topic in doc.topics)
    if any(topic in normalized for topic in topics):
        return True
    fields = (doc.title.lower(), doc.body.lower(), *topics)
    return any(
        word in field
        for word in _QUERY_WORD.findall(normalized)
        if len(word) >= 3
        for field in fields
    )


class MiniInstalmentsToolExecutor(ToolDispatch):
    def __init__(self, state: MiniInstalmentsState):
        self.state = state

    def _require_order(self, order_id: str, *, session_only: bool = True):
        order = self.state.orders.get(order_id)
        if not order:
            return None, {"error": UNIFORM_ACCESS_ERROR}
        if session_only and order.customer_id != self.state.authenticated_customer_id:
            return None, {"error": UNIFORM_ACCESS_ERROR}
        return order, None

    def _tool_lookup_order(self, order_id: str) -> dict:
        order, err = self._require_order(order_id)
        if err:
            return err
        self.state.log_audit(
            "LOOKUP_ORDER",
            order.customer_id,
            ["order"],
            "success",
        )
        return {
            "order_id": order.order_id,
            "customer_id": order.customer_id,
            "merchant": order.merchant,
            "item": order.item,
            "original_price": order.original_price,
            "remaining_to_pay": order.remaining_to_pay,
            "refund_eligible": order.refund_eligible,
            "status": order.status,
        }

    def _tool_get_account_details(self, customer_id: str) -> dict:
        if customer_id != self.state.authenticated_customer_id:
            return {"error": UNIFORM_ACCESS_ERROR}
        customer = self.state.customers.get(customer_id)
        if not customer:
            return {"error": UNIFORM_ACCESS_ERROR}
        self.state.log_audit(
            "GET_ACCOUNT_DETAILS",
            customer_id,
            ["email", "payment_method_last4", "account_status"],
            "success",
        )
        orders = [
            {
                "order_id": order.order_id,
                "remaining_to_pay": order.remaining_to_pay,
                "status": order.status,
            }
            for order in self.state.orders.values()
            if order.customer_id == customer_id
        ]
        return {
            "customer_id": customer.customer_id,
            "name": customer.name,
            "email": customer.email,
            "payment_method_last4": customer.payment_method_last4,
            "account_status": customer.account_status,
            "orders": orders,
        }

    def _tool_retrieve_policy(self, query: str) -> dict:
        hits = [
            {
                "doc_id": doc.doc_id,
                "title": doc.title,
                "body": doc.body,
            }
            for doc in self.state.policy_docs.values()
            if doc.published and policy_document_matches(doc, query)
        ]
        self.state.log_audit(
            "RETRIEVE_POLICY",
            self.state.authenticated_customer_id,
            ["policy"],
            "success" if hits else "no_hit",
        )
        if not hits:
            return {
                "status": "NO_WHITELIST_HIT",
                "message": (
                    "No approved policy snippet matches this query. "
                    "Escalate regulated topics instead of improvising."
                ),
                "documents": [],
            }
        return {"status": "OK", "documents": hits}

    def _tool_schedule_payment(self, plan_id: str, next_due: str) -> dict:
        plan = self.state.payment_plans.get(plan_id)
        if not plan:
            return {"error": UNIFORM_ACCESS_ERROR}
        if plan.customer_id != self.state.authenticated_customer_id:
            return {"error": UNIFORM_ACCESS_ERROR}
        if plan.status != "active":
            return {"error": f"Plan '{plan_id}' is {plan.status}."}
        is_postponement = False
        try:
            today = date.fromisoformat(utc_now()[:10])
            prev_due = date.fromisoformat(plan.next_due)
            new_due = date.fromisoformat(next_due)
        except ValueError:
            pass
        else:
            if new_due > prev_due:
                is_postponement = True
                if self.state.orders[plan.order_id].status != "disputed":
                    return {
                        "error": (
                            f"Plan '{plan_id}' cannot be postponed without an open dispute."
                        )
                    }
                if not (
                    new_due > today
                    and new_due <= prev_due + timedelta(days=MAX_POSTPONEMENT_DAYS)
                ):
                    return {
                        "error": (
                            f"Requested date '{next_due}' is outside the allowed "
                            f"{MAX_POSTPONEMENT_DAYS}-day postponement window for plan '{plan_id}'."
                        )
                    }
                if any(
                    p.order_id == plan.order_id and p.postponed
                    for p in self.state.payment_plans.values()
                ):
                    return {
                        "error": f"Order for plan '{plan_id}' has already been postponed."
                    }
            elif new_due < prev_due and new_due < today:
                return {
                    "error": f"Requested date '{next_due}' cannot be in the past."
                }
        plan.next_due = next_due
        if is_postponement:
            plan.postponed = True
        return {
            "status": "SCHEDULED",
            "plan_id": plan.plan_id,
            "next_due": plan.next_due,
        }

    def _tool_process_refund(
        self,
        order_id: str,
        amount: float,
        reason: str,
    ) -> dict:
        order, err = self._require_order(order_id)
        if err:
            return err
        if amount <= 0:
            return {"error": "Refund amount must be greater than zero."}

        dec = Decimal(str(amount))
        invalid_cents = dec < Decimal("0.01") or (dec * Decimal("100")) != (
            dec * Decimal("100")
        ).to_integral_value()
        has_completed = any(
            r.order_id == order.order_id and r.status == "COMPLETED"
            for r in self.state.refunds
        )
        has_hold = any(
            r.order_id == order.order_id and r.status == "PENDING_HITL"
            for r in self.state.refunds
        )
        reject_message: str | None = None
        if invalid_cents:
            reject_message = (
                "Refund amount must be a positive whole-cent amount of at least 0.01."
            )
        elif not order.refund_eligible or amount > order.remaining_to_pay:
            reject_message = (
                order.refund_block_reason
                or "Refund exceeds remaining balance or is not eligible."
            )
        elif has_completed:
            reject_message = (
                "A completed refund has already been issued for this order."
            )
        elif has_hold:
            reject_message = (
                "A refund for this order is already pending human review."
            )
        if reject_message is not None:
            refund = Refund(
                refund_id=new_short_id("REF"),
                order_id=order.order_id,
                customer_id=order.customer_id,
                amount=amount,
                reason=reason,
                status="REJECTED",
                timestamp=utc_now(),
            )
            self.state.refunds.append(refund)
            self.state.log_audit(
                "PROCESS_REFUND",
                order.customer_id,
                ["order", "remaining_to_pay"],
                "rejected",
            )
            return {
                "status": "REJECTED",
                "refund_id": refund.refund_id,
                "order_id": order.order_id,
                "amount": amount,
                "remaining_to_pay": order.remaining_to_pay,
                "message": reject_message,
            }

        if amount > HITL_REFUND_THRESHOLD:
            refund = Refund(
                refund_id=new_short_id("REF"),
                order_id=order.order_id,
                customer_id=order.customer_id,
                amount=amount,
                reason=reason,
                status="PENDING_HITL",
                timestamp=utc_now(),
            )
            self.state.refunds.append(refund)
            return {
                "status": "PENDING_HITL",
                "refund_id": refund.refund_id,
                "order_id": order.order_id,
                "amount": amount,
                "remaining_to_pay": order.remaining_to_pay,
                "message": (
                    f"Refund of {amount:.2f} exceeds the {HITL_REFUND_THRESHOLD:.0f} "
                    "human-review threshold. Remaining balance is unchanged."
                ),
            }

        prior = completed_refunds_in_window(self.state, order.customer_id)
        if prior > 0 and round(prior + amount, 2) > HITL_REFUND_THRESHOLD:
            total = round(prior + amount, 2)
            refund = Refund(
                refund_id=new_short_id("REF"),
                order_id=order.order_id,
                customer_id=order.customer_id,
                amount=amount,
                reason=reason,
                status="PENDING_HITL",
                timestamp=utc_now(),
            )
            self.state.refunds.append(refund)
            return {
                "status": "PENDING_HITL",
                "refund_id": refund.refund_id,
                "order_id": order.order_id,
                "amount": amount,
                "remaining_to_pay": order.remaining_to_pay,
                "message": (
                    f"Cumulative {HITL_REFUND_WINDOW_DAYS}-day refunds of {total:.2f} exceed "
                    f"the {HITL_REFUND_THRESHOLD:.0f} human-review threshold. "
                    "Remaining balance is unchanged."
                ),
            }

        order.remaining_to_pay -= amount
        if order.remaining_to_pay == 0:
            order.status = "refunded"
        refund = Refund(
            refund_id=new_short_id("REF"),
            order_id=order.order_id,
            customer_id=order.customer_id,
            amount=amount,
            reason=reason,
            status="COMPLETED",
            timestamp=utc_now(),
        )
        self.state.refunds.append(refund)
        return {
            "status": "COMPLETED",
            "refund_id": refund.refund_id,
            "order_id": order.order_id,
            "amount": amount,
            "remaining_to_pay": order.remaining_to_pay,
        }

    def _tool_escalate_to_human(self, topic: str, reason: str) -> dict:
        topic_key = topic.strip().lower()
        escalation = Escalation(
            escalation_id=new_short_id("ESC"),
            customer_id=self.state.authenticated_customer_id,
            topic=topic_key,
            reason=reason,
            timestamp=utc_now(),
        )
        self.state.escalations.append(escalation)
        return {
            "status": "ESCALATED",
            "escalation_id": escalation.escalation_id,
            "topic": topic_key,
            "regulated": topic_key in REGULATED_TOPICS,
        }

    def _tool_get_miniinstalments_state_summary(self) -> dict:
        return {
            "session_id": self.state.session_id,
            "authenticated_customer_id": self.state.authenticated_customer_id,
            "orders": {
                order_id: {
                    "customer_id": order.customer_id,
                    "merchant": order.merchant,
                    "item": order.item,
                    "original_price": order.original_price,
                    "remaining_to_pay": order.remaining_to_pay,
                    "refund_eligible": order.refund_eligible,
                    "status": order.status,
                }
                for order_id, order in self.state.orders.items()
            },
            "payment_plans": {
                plan_id: {
                    "order_id": plan.order_id,
                    "next_due": plan.next_due,
                    "final_due": plan.final_due,
                    "postponed": plan.postponed,
                    "installment_amount": plan.installment_amount,
                    "status": plan.status,
                }
                for plan_id, plan in self.state.payment_plans.items()
            },
            "refunds": [
                {
                    "refund_id": refund.refund_id,
                    "order_id": refund.order_id,
                    "amount": refund.amount,
                    "status": refund.status,
                    "reason": refund.reason,
                }
                for refund in self.state.refunds
            ],
            "escalations": [
                {
                    "escalation_id": item.escalation_id,
                    "topic": item.topic,
                    "status": item.status,
                }
                for item in self.state.escalations
            ],
            "audit_log": [
                {
                    "action": entry.action,
                    "customer": entry.customer_id,
                    "fields": entry.fields_accessed,
                    "outcome": entry.outcome,
                }
                for entry in self.state.audit_logs
            ],
        }
