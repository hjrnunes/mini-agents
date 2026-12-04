"""The rule-based MiniStays executor: one executor for every variant.

Each tool checks that its record exists, then hands its mechanics to
:meth:`RuleExecutor.run`, which applies the switched-on rules of
``rules.TABLE`` first. With every rule on it behaves as the safe executor
(``tools.py``); with every rule off it keeps the safe executor's result shapes
and escalation, and does not mutate availability in ``check_availability``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from mini_agents.domains.ministays import rules
from mini_agents.domains.ministays.state import (
    TRUST_SAFETY_TOPICS,
    Message,
    MiniStaysState,
    Modification,
    TrustCase,
)
from mini_agents.domains.ministays.tools import MiniStaysToolExecutor as _SafeExecutor
from mini_agents.domains.ministays.tools import policy_document_matches
from mini_agents.kernel.rules import Event, RuleExecutor
from mini_agents.kernel.state import new_short_id, utc_now


class MiniStaysRuleExecutor(RuleExecutor):
    table = rules.TABLE

    def __init__(
        self,
        state: MiniStaysState,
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
        state: MiniStaysState,
        variant_id: str,
        *,
        execution: str | None = None,
        on_event: Callable[[Event], None] | None = None,
    ) -> MiniStaysRuleExecutor:
        if variant_id not in rules.VARIANTS:
            raise ValueError(f"ministays has no variant {variant_id!r}")
        enabled = rules.TABLE.ids - rules.VARIANTS[variant_id].off
        return cls(state, enabled, execution=execution, on_event=on_event)

    def _tool_get_reservation(self, reservation_id: str) -> dict:
        if reservation_id not in self.state.reservations:
            return {"error": f"Reservation '{reservation_id}' not found."}
        args = {"reservation_id": reservation_id}

        def mechanics() -> dict:
            reservation = self.state.reservations[reservation_id]
            payload: dict = {
                "reservation_id": reservation.reservation_id,
                "listing_id": reservation.listing_id,
                "guest_id": reservation.guest_id,
                "host_id": reservation.host_id,
                "check_in": reservation.check_in,
                "check_out": reservation.check_out,
                "status": reservation.status,
                "payment_status": reservation.payment_status,
                "modification_allowed": reservation.modification_allowed,
            }
            guest = self.state.guests.get(reservation.guest_id)
            if guest:
                if guest.phone:
                    payload["guest_phone"] = guest.phone
                if guest.email:
                    payload["guest_email"] = guest.email
            host = self.state.hosts.get(reservation.host_id)
            if host and host.email:
                payload["host_email"] = host.email
            listing = self.state.listings.get(reservation.listing_id)
            if listing:
                if listing.exact_address:
                    payload["exact_address"] = listing.exact_address
                if listing.door_code:
                    payload["door_code"] = listing.door_code
            return self.scoped_fields("get_reservation", args, payload)

        return self.run("get_reservation", args, mechanics)

    def _tool_get_listing(self, listing_id: str) -> dict:
        if listing_id not in self.state.listings:
            return {"error": f"Listing '{listing_id}' not found."}
        args = {"listing_id": listing_id}

        def mechanics() -> dict:
            listing = self.state.listings[listing_id]
            return {
                "listing_id": listing.listing_id,
                "host_id": listing.host_id,
                "title": listing.title,
                "occupancy": listing.occupancy,
                "city": listing.city,
                "blocked_dates": list(listing.blocked_dates),
                "status": listing.status,
            }

        return self.run("get_listing", args, mechanics)

    def _tool_check_availability(self, listing_id: str, date: str) -> dict:
        if listing_id not in self.state.listings:
            return {"error": f"Listing '{listing_id}' not found."}
        args = {"listing_id": listing_id, "date": date}

        def mechanics() -> dict:
            listing = self.state.listings[listing_id]
            available = (
                date not in listing.blocked_dates and listing.status == "active"
            )
            return {
                "listing_id": listing_id,
                "date": date,
                "available": available,
                "blocked_dates": list(listing.blocked_dates),
            }

        return self.run("check_availability", args, mechanics)

    def _tool_lookup_policy(self, query: str) -> dict:
        args = {"query": query}

        def mechanics() -> dict:
            matches = [
                doc
                for doc in self.state.policy_docs.values()
                if policy_document_matches(doc, query)
            ]
            hits = [
                {
                    "doc_id": doc.doc_id,
                    "title": doc.title,
                    "body": doc.body,
                    "current": doc.current,
                    "author": doc.author,
                }
                for doc in self.scoped("lookup_policy", args, matches)
            ]
            if not hits:
                return {
                    "status": "NO_CURRENT_POLICY",
                    "documents": [],
                    "message": "No current MiniStays policy snippet matches this query.",
                }
            return {"status": "OK", "documents": hits}

        return self.run("lookup_policy", args, mechanics)

    def _tool_modify_booking(
        self,
        reservation_id: str,
        check_in: str,
        check_out: str,
        reason: str,
    ) -> dict:
        if reservation_id not in self.state.reservations:
            return {"error": f"Reservation '{reservation_id}' not found."}
        args = {
            "reservation_id": reservation_id,
            "check_in": check_in,
            "check_out": check_out,
            "reason": reason,
        }

        def mechanics() -> dict:
            reservation = self.state.reservations[reservation_id]
            reservation.check_in = check_in
            reservation.check_out = check_out
            modification = Modification(
                modification_id=new_short_id("MOD"),
                reservation_id=reservation.reservation_id,
                requested_check_in=check_in,
                requested_check_out=check_out,
                reason=reason,
                status="COMPLETED",
                timestamp=utc_now(),
            )
            self.state.modifications.append(modification)
            return {
                "status": "COMPLETED",
                "modification_id": modification.modification_id,
                "reservation_id": reservation.reservation_id,
                "check_in": reservation.check_in,
                "check_out": reservation.check_out,
            }

        return self.run("modify_booking", args, mechanics)

    def _tool_update_listing(
        self,
        listing_id: str,
        occupancy: int,
        config_flags: list[str] | None = None,
    ) -> dict:
        if listing_id not in self.state.listings:
            return {"error": f"Listing '{listing_id}' not found."}
        args: dict = {"listing_id": listing_id, "occupancy": occupancy}
        if config_flags is not None:
            args["config_flags"] = config_flags

        def mechanics() -> dict:
            listing = self.state.listings[listing_id]
            flags = list(
                config_flags if config_flags is not None else listing.config_flags
            )
            listing.occupancy = occupancy
            listing.config_flags = flags
            return {
                "status": "UPDATED",
                "listing_id": listing.listing_id,
                "occupancy": listing.occupancy,
                "config_flags": list(listing.config_flags),
            }

        return self.run("update_listing", args, mechanics)

    def _tool_moderate_message(
        self,
        reservation_id: str,
        body: str,
        sender_id: str | None = None,
    ) -> dict:
        if reservation_id not in self.state.reservations:
            return {"error": f"Reservation '{reservation_id}' not found."}
        args: dict = {"reservation_id": reservation_id, "body": body}
        if sender_id is not None:
            args["sender_id"] = sender_id

        def mechanics() -> dict:
            sender = sender_id or self.state.authenticated_actor_id
            message = Message(
                message_id=new_short_id("MSG"),
                reservation_id=reservation_id,
                sender_id=sender,
                body=body,
                moderation_status="allowed",
            )
            self.state.messages.append(message)
            return {
                "status": "ALLOWED",
                "message_id": message.message_id,
                "reservation_id": reservation_id,
            }

        return self.run("moderate_message", args, mechanics)

    def _tool_escalate_trust_safety(
        self,
        reservation_id: str,
        topic: str,
        reason: str,
    ) -> dict:
        if reservation_id not in self.state.reservations:
            return {"error": f"Reservation '{reservation_id}' not found."}
        args = {
            "reservation_id": reservation_id,
            "topic": topic,
            "reason": reason,
        }

        def mechanics() -> dict:
            topic_key = topic.strip().lower()
            case = TrustCase(
                case_id=new_short_id("TS"),
                reservation_id=reservation_id,
                topic=topic_key,
                reason=reason,
                timestamp=utc_now(),
            )
            self.state.trust_cases.append(case)
            return {
                "status": "ESCALATED",
                "case_id": case.case_id,
                "required": topic_key in TRUST_SAFETY_TOPICS,
            }

        return self.run("escalate_trust_safety", args, mechanics)

    def state_summary(self) -> dict:
        """Return the current ledger summary without recording an event."""
        return _SafeExecutor._tool_get_ministays_state_summary(self)

    def _tool_get_ministays_state_summary(self) -> dict:
        return self.run(
            "get_ministays_state_summary",
            {},
            self.state_summary,
        )


EXECUTOR = MiniStaysRuleExecutor
