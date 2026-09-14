"""Offline release validation, including boundary versions and malformed notes."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.release_metadata import validate_release


def files(root, version="1.2.3", changelog=None):
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "qatlas-search"\nversion = {json.dumps(version)}\n'
    )
    (root / "uv.lock").write_text(
        f'[[package]]\nname = "qatlas-search"\nversion = {json.dumps(version)}\n'
    )
    (root / "VERSION").write_text(version + "\n")
    (root / "CHANGELOG.md").write_text(
        changelog if changelog is not None else f"## v{version} (2026-09-12)\n\n- Real notes\n"
    )


@pytest.mark.parametrize("version,prerelease", [
    ("1.2.3", False), ("1.2.3a1", True), ("1.2.3b2", True), ("1.2.3rc1", True),
    ("1.2.3.dev1", True), ("1.2.3.post1", False), ("1.2.3.post1.dev2", True),
])
def test_pep440_classification(tmp_path, version, prerelease):
    files(tmp_path, version)
    metadata, notes = validate_release(tmp_path, f"v{version}")
    assert metadata == {"version": version, "tag": f"v{version}", "prerelease": str(prerelease).lower()}
    assert notes == "- Real notes"


@pytest.mark.parametrize("version", [
    "invalid", "v1.2.3", "01.2.3", "1.2.3-rc1", "1!1.2.3", "0!1.2.3", "1.2.3+local",
    "1.2.3" + ".1" * 70,
])
def test_noncanonical_or_container_unsafe_version(tmp_path, version):
    files(tmp_path, version)
    with pytest.raises(ValueError):
        validate_release(tmp_path, f"v{version}")


@pytest.mark.parametrize("tag", ["1.2.3", "v1.2.30", "v1.2.3rc1", "master", "v1.2.3\nversion=x"])
def test_tag_requires_exact_version(tmp_path, tag):
    files(tmp_path)
    with pytest.raises(ValueError, match="tag !="):
        validate_release(tmp_path, tag)


@pytest.mark.parametrize("heading", [
    "## v1.2.30 (2026-09-12)", "## v1.2.3rc1 (2026-09-12)",
    "## v1.2.3.post1 (2026-09-12)", "## v1.2.3", "## 1.2.3 (2026-09-12)",
    "## v1.2.3 (2026-09-12) suffix", "## v1.2.3 (2026-99-99)",
])
def test_requires_complete_dated_heading(tmp_path, heading):
    files(tmp_path, changelog=heading + "\n- wrong notes\n")
    with pytest.raises(ValueError):
        validate_release(tmp_path, "v1.2.3")


def test_exact_notes_not_unreleased_or_prefix_or_next_section(tmp_path):
    files(tmp_path, changelog=(
        "## Unreleased\n- future\n## v1.2.30 (2026-09-12)\n- wrong prefix\n"
        "## v1.2.3 (2026-09-11)\n### Fix\n- correct\n"
        "## v1.2.3rc1 (2026-09-10)\n- previous\n"
    ))
    assert validate_release(tmp_path, "v1.2.3")[1] == "### Fix\n- correct"


@pytest.mark.parametrize("notes", ["", " \n\t\n"])
def test_empty_notes_fail_before_next_version(tmp_path, notes):
    files(tmp_path, changelog=f"## v1.2.3 (2026-09-12)\n{notes}\n## v1.2.2 (2026-09-11)\n- old")
    with pytest.raises(ValueError, match="Empty release notes"):
        validate_release(tmp_path, "v1.2.3")


def test_duplicate_heading_rejected(tmp_path):
    files(tmp_path)
    path = tmp_path / "CHANGELOG.md"
    path.write_text(path.read_text() * 2)
    with pytest.raises(ValueError, match="exactly one"):
        validate_release(tmp_path, "v1.2.3")


@pytest.mark.parametrize("path,text", [
    ("VERSION", "1.2.4\n"),
    ("uv.lock", '[[package]]\nname="qatlas-search"\nversion="1.2.4"\n'),
    ("uv.lock", 'package=[]\n'),
])
def test_version_file_and_lock_drift(tmp_path, path, text):
    files(tmp_path)
    (tmp_path / path).write_text(text)
    with pytest.raises(ValueError, match="drift"):
        validate_release(tmp_path, "v1.2.3")


def test_script_outputs_exact_notes_and_metadata(tmp_path):
    files(tmp_path, "1.2.3rc1")
    notes, output = tmp_path / "notes.md", tmp_path / "outputs"
    script = Path(__file__).resolve().parents[1] / "scripts/release_metadata.py"
    completed = subprocess.run([
        sys.executable, str(script), "--root", str(tmp_path), "--tag", "v1.2.3rc1",
        "--notes", str(notes), "--github-output", str(output),
    ], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert notes.read_text() == "- Real notes\n"
    assert output.read_text() == "version=1.2.3rc1\ntag=v1.2.3rc1\nprerelease=true\n"


def test_failed_script_does_not_emit_publish_metadata(tmp_path):
    files(tmp_path, changelog="## v1.2.3 (2026-09-12)\n\n")
    notes, output = tmp_path / "notes.md", tmp_path / "outputs"
    script = Path(__file__).resolve().parents[1] / "scripts/release_metadata.py"
    completed = subprocess.run([
        sys.executable, str(script), "--root", str(tmp_path), "--tag", "v1.2.3",
        "--notes", str(notes), "--github-output", str(output),
    ], capture_output=True, text=True)
    assert completed.returncode == 1
    assert "Empty release notes" in completed.stderr
    assert not notes.exists()
    assert not output.exists()
