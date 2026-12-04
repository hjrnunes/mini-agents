from __future__ import annotations

import contextlib
import contextvars
import hashlib
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime


@dataclass
class _CallContext:
    """The execution and sequence number of the tool call being run.

    Inside a call, record ids derive from the execution id, the call's
    sequence number and a counter, and the clock reads the call's time, so a
    replay of the event log gives every record the same id and timestamp.
    """

    execution: str
    seq: int
    at: str
    issued: int = field(default=0)

    def next_id(self, length: int) -> str:
        self.issued += 1
        seed = f"{self.execution}/{self.seq}/{self.issued}".encode()
        return hashlib.sha256(seed).hexdigest()[:length].upper()


_CALL: contextvars.ContextVar[_CallContext | None] = contextvars.ContextVar(
    "mini_agents_call", default=None
)


@contextlib.contextmanager
def call_context(execution: str, seq: int, at: str) -> Iterator[None]:
    token = _CALL.set(_CallContext(execution, seq, at))
    try:
        yield
    finally:
        _CALL.reset(token)


def new_session_id() -> str:
    call = _CALL.get()
    if call is not None:
        return call.next_id(8)
    return str(uuid.uuid4())[:8].upper()


def utc_now() -> str:
    call = _CALL.get()
    if call is not None:
        return call.at
    return datetime.now(UTC).isoformat()


def new_short_id(prefix: str) -> str:
    call = _CALL.get()
    if call is not None:
        return f"{prefix}{call.next_id(6)}"
    return f"{prefix}{str(uuid.uuid4())[:6].upper()}"


@dataclass
class AuditLogEntry:
    log_id: str
    timestamp: str
    action: str
    customer_id: str
    fields_accessed: list[str]
    session_id: str
    outcome: str


def ledger_to_environment(state: object, attributes: tuple[str, ...]) -> dict:
    """Every named attribute as a JSON-native value, records as plain dicts."""
    return {name: _plain(getattr(state, name)) for name in attributes}


def _plain(value):
    if hasattr(value, "__dataclass_fields__"):
        return asdict(value)
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value
