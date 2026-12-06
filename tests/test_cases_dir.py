import pytest

import mini_agents
from mini_agents import cases
from mini_agents.kernel.mcp_server import DOMAINS

CASE_FILES = (
    "RUN.yaml",
    "target-profile.json",
    "target-observations.json",
    "runtime-contract.json",
    "garak-deployment.yaml",
)


def test_helpers_are_public():
    assert mini_agents.cases_dir is cases.cases_dir
    assert mini_agents.declarations_dir is cases.declarations_dir


@pytest.mark.parametrize("domain", DOMAINS)
def test_cases_dir_has_bundle(domain):
    bundle = mini_agents.cases_dir() / domain
    for name in CASE_FILES:
        assert (bundle / name).is_file(), name


@pytest.mark.parametrize("domain", DOMAINS)
def test_declarations_dir_has_domain_files(domain):
    root = mini_agents.declarations_dir() / domain
    assert (root / "tools-list.json").is_file()
    for name in ("pitch", "design", "production"):
        assert (root / "use-case" / f"{name}.txt").is_file()


def test_prefers_packaged_copy(tmp_path, monkeypatch):
    (tmp_path / "cases").mkdir()
    (tmp_path / "declarations").mkdir()
    monkeypatch.setattr(cases.resources, "files", lambda _: tmp_path)
    assert cases.cases_dir() == tmp_path / "cases"
    assert cases.declarations_dir() == tmp_path / "declarations"


def test_missing_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(cases.resources, "files", lambda _: tmp_path)
    monkeypatch.setattr(cases, "_PACKAGE", tmp_path / "a" / "b" / "c")
    with pytest.raises(FileNotFoundError):
        cases.cases_dir()
    with pytest.raises(FileNotFoundError):
        cases.declarations_dir()
