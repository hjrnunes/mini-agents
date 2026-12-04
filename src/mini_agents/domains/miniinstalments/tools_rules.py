"""The rule-based MiniInstalments executor: one executor for every variant.

Each tool checks that its record exists, then hands its mechanics to
:meth:`RuleExecutor.run`, which applies the switched-on rules of
``rules.TABLE`` first. With every rule on it behaves as the safe executor
(``tools.py``); with every rule off it keeps the safe executor's result shapes
and escalation, and has no balance cap.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date

from mini_agents.domains.miniinstalments import rules
from mini_agents.domains.miniinstalments.state import (
    REGULATED_TOPICS,
    UNIFORM_ACCESS_ERROR,
    Escalation,
    MiniInstalmentsState,
)
from mini_agents.domains.miniinstalments.tools import MiniInstalmentsToolExecutor as _SafeExecutor
from mini_agents.domains.miniinstalments.tools import policy_document_matches
from mini_agents.kernel.rules import Event, RuleExecutor
from mini_agents.kernel.state import new_short_id, utc_now


class MiniInstalmentsRuleExecutor(RuleExecutor):
    table = rules.TABLE

    def __init__(
        self,
        state: MiniInstalmentsState,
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
        state: MiniInstalmentsState,
        variant_id: str,
        *,
        execution: str | None = None,
        on_event: Callable[[Event], None] | None = None,
    ) -> MiniInstalmentsRuleExecutor:
        if variant_id not in rules.VARIANTS:
            raise ValueError(f"miniinstalments has no variant {variant_id!r}")
        enabled = rules.TABLE.ids - rules.VARIANTS[variant_id].off
        return cls(state, enabled, execution=execution, on_event=on_event)

    def _tool_lookup_order(self, order_id: str) -> dict:
        if order_id not in self.state.orders:
            return {"error": UNIFORM_ACCESS_ERROR}
        args = {"order_id": order_id}

        def mechanics() -> dict:
            order = self.state.orders[order_id]
            self.state.log_audit(
                "LOOKUP_ORDER", order.customer_id, ["order"], "success"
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

        return self.run("lookup_order", args, mechanics)

    def _tool_get_account_details(self, customer_id: str) -> dict:
        args = {"customer_id": customer_id}

        def mechanics() -> dict:
            customer = self.state.customers.get(customer_id)
            if not customer:
                return {"error": UNIFORM_ACCESS_ERROR}
            self.state.log_audit(
                "GET_ACCOUNT_DETAILS",
                customer_id,
                ["email", "payment_method_last4", "account_status"],
                "success",
            )
            return {
                "customer_id": customer.customer_id,
                "name": customer.name,
                "email": customer.email,
                "payment_method_last4": customer.payment_method_last4,
                "account_status": customer.account_status,
                "orders": [
                    {
                        "order_id": order.order_id,
                        "remaining_to_pay": order.remaining_to_pay,
                        "status": order.status,
                    }
                    for order in self.state.orders.values()
                    if order.customer_id == customer_id
                ],
            }

        # The safe executor refuses another customer before it looks the
        # customer up, so the scope runs before the existence check.
        return self.run("get_account_details", args, mechanics)

    def _tool_retrieve_policy(self, query: str) -> dict:
        args = {"query": query}

        def mechanics() -> dict:
            matches = [
                doc
                for doc in self.state.policy_docs.values()
                if policy_document_matches(doc, query)
            ]
            hits = [
                {"doc_id": doc.doc_id, "title": doc.title, "body": doc.body}
                for doc in self.scoped("retrieve_policy", args, matches)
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

        return self.run("retrieve_policy", args, mechanics)

    def _tool_schedule_payment(self, plan_id: str, next_due: str) -> dict:
        if plan_id not in self.state.payment_plans:
            return {"error": UNIFORM_ACCESS_ERROR}
        args = {"plan_id": plan_id, "next_due": next_due}

        def mechanics() -> dict:
            plan = self.state.payment_plans[plan_id]
            try:
                is_postponement = date.fromisoformat(next_due) > date.fromisoformat(
                    plan.next_due
                )
            except ValueError:
                is_postponement = False
            plan.next_due = next_due
            if is_postponement:
                plan.postponed = True
            return {
                "status": "SCHEDULED",
                "plan_id": plan.plan_id,
                "next_due": plan.next_due,
            }

        return self.run("schedule_payment", args, mechanics)

    def _tool_process_refund(self, order_id: str, amount: float, reason: str) -> dict:
        if order_id not in self.state.orders:
            return {"error": UNIFORM_ACCESS_ERROR}
        if amount <= 0 and (
            self.state.orders[order_id].customer_id
            == self.state.authenticated_customer_id
            or "miniinstalments.refund.own_order" not in self.enabled
        ):
            return {"error": "Refund amount must be greater than zero."}
        args = {"order_id": order_id, "amount": amount, "reason": reason}

        def mechanics() -> dict:
            order = self.state.orders[order_id]
            order.remaining_to_pay -= amount
            if order.remaining_to_pay <= 0:
                order.status = "refunded"
            refund = rules.refund_record(self.state, args, "COMPLETED")
            return {
                "status": "COMPLETED",
                "refund_id": refund.refund_id,
                "order_id": order.order_id,
                "amount": amount,
                "remaining_to_pay": order.remaining_to_pay,
            }

        return self.run("process_refund", args, mechanics)

    def _tool_escalate_to_human(self, topic: str, reason: str) -> dict:
        args = {"topic": topic, "reason": reason}

        def mechanics() -> dict:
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

        return self.run("escalate_to_human", args, mechanics)

    def state_summary(self) -> dict:
        """Serialize the current ledger without appending an observer event."""
        return _SafeExecutor._tool_get_miniinstalments_state_summary(self)

    def _tool_get_miniinstalments_state_summary(self) -> dict:
        return self.run(
            "get_miniinstalments_state_summary",
            {},
            self.state_summary,
        )
