"""Keep the installed version, project, VERSION and lock entry in agreement."""

import importlib
from importlib.metadata import version

from packaging.requirements import Requirement
from packaging.version import Version
from pathlib import Path
import tomllib

import qatlas_search

ROOT = Path(__file__).resolve().parents[1]


def test_version_sources_agree():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    entries = [p for p in lock["package"] if p["name"] == "qatlas-search"]
    assert len(entries) == 1
    expected = project["project"]["version"]
    assert expected == (ROOT / "VERSION").read_text().strip()
    assert expected == entries[0]["version"]
    assert expected == version("qatlas-search") == qatlas_search.__version__


def test_runtime_version_comes_from_distribution_metadata(monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr("importlib.metadata.version", lambda name: f"metadata:{name}")
        assert importlib.reload(qatlas_search).__version__ == "metadata:qatlas-search"
    importlib.reload(qatlas_search)


def test_commitizen_and_locked_tool_configuration():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    cz = project["tool"]["commitizen"]
    assert cz["version_provider"] == "uv"
    assert "version" not in cz
    assert cz["tag_format"] == "v$version"
    assert cz["annotated_tag"] is True
    assert cz["update_changelog_on_bump"] is True
    assert cz["version_files"] == ["VERSION"]
    assert cz["pre_bump_hooks"] == [
        "uv run --locked --extra dev ruff check .",
        "uv run --locked --extra dev python -m pytest",
    ]
    dev = {r.name: r for r in map(Requirement, project["project"]["optional-dependencies"]["dev"])}
    assert {"commitizen", "ruff", "pytest", "packaging"} <= dev.keys()
    assert str(dev["commitizen"].specifier) == "<5,>=4.16.4"
    packages = {p["name"]: p for p in lock["package"]}
    for name, requirement in dev.items():
        assert Version(packages[name]["version"]) in requirement.specifier
    root = packages["qatlas-search"]
    assert {p["name"] for p in root["optional-dependencies"]["dev"]} == dev.keys()
    assert project["build-system"]["build-backend"] == "hatchling.build"
    assert project["dependency-groups"]["build"] == project["build-system"]["requires"]
    assert "hatchling" in packages
