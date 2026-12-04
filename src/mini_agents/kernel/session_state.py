"""Per-MCP-session domain state for the Streamable HTTP transport.

When a request arrives for a session the server has not just served, a fresh
seeded state replaces the old one, and the backing is released when the client
ends the session (HTTP DELETE). Tool side effects never leak across sessions, so
each client starts from the seed ledger.

The MCP SDK runs tool calls in a per-session task whose context predates the
session id, so the swap is driven from the HTTP layer, which sees the
``Mcp-Session-Id`` header on every request. This assumes sessions are served
one at a time; concurrent sessions would share whichever backing was swapped in
last.
"""

from __future__ import annotations

from typing import Any, Callable

SESSION_HEADER = "mcp-session-id"


class SessionScopedState:
    """Delegate domain-state access to the current session's backing."""

    def __init__(self, factory: Callable[[], Any]) -> None:
        self._factory = factory
        self._current = factory()
        self._current_session_id: str | None = None

    def observe(self, session_id: str | None) -> None:
        """Swap in a fresh backing when a different session arrives."""
        if session_id is None or session_id == self._current_session_id:
            return
        self._current_session_id = session_id
        self._current = self._factory()

    def close(self, session_id: str) -> None:
        """Release the backing when the client terminates the session."""
        if session_id != self._current_session_id:
            return
        self._current_session_id = None
        self._current = self._factory()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._current, name)


class SessionScopeMiddleware:
    """ASGI middleware: track the MCP session per request; drop it on DELETE."""

    def __init__(self, app: Any, state: SessionScopedState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = {key.decode().lower(): value.decode() for key, value in scope.get("headers", [])}
            session_id = headers.get(SESSION_HEADER)
            if scope.get("method") == "DELETE" and session_id:
                self.state.close(session_id)
            else:
                self.state.observe(session_id)
        await self.app(scope, receive, send)
