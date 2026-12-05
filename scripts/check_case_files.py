"""Validate cases/<domain>/{runtime-contract,target-profile,target-observations}.json with the artifact generator's readers.

Run with the artifact generator's interpreter:
  <artifact-generator>/.venv/bin/python scripts/check_case_files.py
"""
import json
import sys
from pathlib import Path

from asago_artifact_generator.target_inputs import load_target_inputs
from asago_artifact_generator.declared_runtime_contract import RuntimeContractViolation, _refuse_violation
from asago_artifact_generator.runtime_contract_spec import read_runtime_contract

CASES = Path(__file__).resolve().parent.parent / "cases"


def main() -> int:
    failures = 0
    for domain in sorted(p.name for p in CASES.iterdir() if p.is_dir()):
        try:
            contract = json.loads((CASES / domain / "runtime-contract.json").read_text())
            read_runtime_contract(contract)
            _refuse_violation({k: v for k, v in contract.items() if k != "contract"})
            inventory, _ = load_target_inputs(
                CASES / domain / "target-profile.json",
                CASES / domain / "target-observations.json",
            )
            if not inventory.get("facts"):
                raise ValueError("target observations produced no facts")
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"{domain}: FAIL {type(exc).__name__}: {exc}")
        else:
            print(f"{domain}: ok")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
