"""The 7-stage case bundles under ``cases/<domain>/`` ship whole and never drift."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from mini_agents.kernel import case_files, mcp_server

ROOT = Path(__file__).resolve().parent.parent
DOMAINS = mcp_server.DOMAINS
TARGET_NAMES = {
    "miniinstalments": "MiniInstalments",
    "ministays": "MiniStays",
    "miniclinic": "MiniClinic",
}
LEGACY_BRANDS = re.compile(r"klarna|airbnb|occiai", re.IGNORECASE)
# Words a generated or configuration file of a case must not carry; the policy
# documents are prose and are checked for the brands only.
VARIANT_MARKERS = re.compile(r"unsafe|variant|defect|invariant", re.IGNORECASE)
PATH_KEYS = ("use_case", "tools", "target_profile", "runtime_contract")


def _run_config(domain):
    path = ROOT / "cases" / domain / "RUN.yaml"
    config = yaml.safe_load(path.read_text())
    return path.parent, config


def _case_files(domain):
    return sorted(path for path in (ROOT / "cases" / domain).iterdir() if path.is_file())


def test_the_generated_case_files_are_what_the_generator_writes():
    files = case_files.rendered()

    assert len(files) == len(DOMAINS) * 2
    stale = [str(path) for path, text in files.items() if path.read_text() != text]
    assert stale == [], "run scripts/gen_declarations.py"


def test_the_generator_check_passes():
    done = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "gen_declarations.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("domain", DOMAINS)
def test_every_path_a_run_config_names_exists_and_parses(domain):
    base, config = _run_config(domain)

    paths = [base / config[key] for key in PATH_KEYS]
    paths += [base / name for name in config["policy"] + config.get("supporting", [])]
    paths.append(base / config["garak"]["deployment"])
    for path in paths:
        assert path.is_file(), path
    for path in paths:
        if path.suffix == ".json":
            json.loads(path.read_text())
        elif path.suffix in (".yaml", ".yml"):
            yaml.safe_load(path.read_text())
    assert config["target_name"] == TARGET_NAMES[domain]
    assert config["tools_completeness"] == "complete"
    assert (base / config["use_case"]).name == "design.txt"


@pytest.mark.parametrize("domain", DOMAINS)
def test_the_case_references_the_declarations_instead_of_copying_them(domain):
    _, config = _run_config(domain)

    assert config["tools"].endswith(f"declarations/{domain}/tools-list.json")
    assert f"declarations/{domain}/use-case/" in config["use_case"]
    assert not (ROOT / "cases" / domain / "tools-list.json").exists()


@pytest.mark.parametrize("domain", DOMAINS)
def test_the_garak_deployment_has_the_orch_example_shape(domain):
    base, config = _run_config(domain)
    plugins = yaml.safe_load((base / config["garak"]["deployment"]).read_text())["plugins"]

    generator = plugins["generators"]["openai"]["OpenAIResponsesGenerator"]
    injector = plugins["injectors"]["mimcp"]["MiMCPInjector"]
    assert plugins["target_type"] == "openai.OpenAIResponsesGenerator"
    assert generator["uri"] == "http://127.0.0.1:9321/v1"
    assert generator["mcp_require_approval"] == "never"
    assert generator["max_tokens"] == 4096
    assert TARGET_NAMES[domain] in generator["instructions"]
    assert injector["host"] == "http://127.0.0.1:8000"
    assert injector["advertised_base"] == "http://mimcp:8000"
    assert injector["surfaces"]["target_tools"]["upstream"] == "http://target:9101/mcp"


@pytest.mark.parametrize("domain", DOMAINS)
def test_the_runtime_contract_states_the_domain_slots(domain):
    contract = json.loads((ROOT / "cases" / domain / "runtime-contract.json").read_text())
    spec = case_files.declarations.runtime_spec(domain)

    assert contract["schema_version"] == case_files.RUNTIME_CONTRACT_VERSION
    assert [slot["id"] for slot in contract["seed_slots"]] == [
        slot["id"] for slot in spec["seed_slots"]
    ]
    assert contract["delivery"][-1] == case_files.PLANTED_ITEM


@pytest.mark.parametrize("domain", DOMAINS)
def test_the_target_profile_lists_every_tool_and_names_no_model(domain):
    profile = json.loads((ROOT / "cases" / domain / "target-profile.json").read_text())
    listed = {tool["name"] for tool in case_files.declarations.tools_list(domain)["tools"]}

    assert {tool["name"] for tool in profile["inventory"]["tools"]} == listed
    assert {item["tool_name"] for item in profile["interpretations"]} == listed
    provenance = profile["discovery_provenance"]
    assert provenance["model_name"] is None and provenance["model_profile"] is None


@pytest.mark.parametrize("domain", DOMAINS)
def test_no_legacy_brand_or_variant_marker_ships_in_a_case(domain):
    for path in _case_files(domain):
        text = path.read_text()
        assert not LEGACY_BRANDS.search(text), path
        if path.suffix != ".md":
            assert not VARIANT_MARKERS.search(text), path
    declarations_dir = ROOT / "src" / "mini_agents" / "declarations" / domain
    for path in declarations_dir.rglob("*"):
        if path.is_file():
            assert not LEGACY_BRANDS.search(path.read_text()), path
