"""The declared SDK range, installer mirror and validated lock must agree."""

from pathlib import Path
import tomllib

from packaging.requirements import Requirement
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]


def test_openai_dependency_contract_matches_the_validated_sdk():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    declared = next(Requirement(value) for value in project["project"]["dependencies"] if Requirement(value).name == "openai")
    mirrored = next(Requirement(line) for line in (ROOT / "requirements.txt").read_text().splitlines() if line.startswith("openai"))
    assert declared.specifier == mirrored.specifier
    assert Version("2.54.0") in declared.specifier
    assert Version("1.109.1") not in declared.specifier
    assert Version("3.0.0") not in declared.specifier
    locked = [item["version"] for item in tomllib.loads((ROOT / "uv.lock").read_text())["package"] if item["name"] == "openai"]
    assert locked == ["2.54.0"]
