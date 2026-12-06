"""Locate the case bundles and declarations shipped with mini-agents."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent


def _packaged(name: str) -> Path | None:
    path = Path(str(resources.files("mini_agents") / name))
    return path if path.is_dir() else None


def cases_dir() -> Path:
    """The directory holding ``<domain>/RUN.yaml`` bundles.

    A wheel install carries it as ``mini_agents/cases``; a source checkout
    keeps it at the repository root.
    """
    for candidate in (_packaged("cases"), _PACKAGE.parents[1] / "cases"):
        if candidate is not None and candidate.is_dir():
            return candidate
    raise FileNotFoundError("mini-agents cases directory not found")


def declarations_dir() -> Path:
    """The directory holding ``<domain>/{tools-list.json,use-case/...}``."""
    for candidate in (_packaged("declarations"), _PACKAGE / "declarations"):
        if candidate is not None and candidate.is_dir():
            return candidate
    raise FileNotFoundError("mini-agents declarations directory not found")
