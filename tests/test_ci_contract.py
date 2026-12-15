"""Static release/Docker safeguards; these do not replace an actual build/run."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_release_workflow_gates_and_ordering():
    flow = yaml.load((ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
    assert flow["on"]["push"] == {"branches": ["master"], "tags": ["v*"]}
    assert flow["on"]["pull_request"]["branches"] == ["master"]
    assert "workflow_dispatch" in flow["on"]
    assert flow["permissions"] == {"contents": "read"}
    assert flow["concurrency"]["cancel-in-progress"] == "false"
    assert flow["concurrency"]["group"] == "release-${{ github.ref }}"
    test = flow["jobs"]["test"]
    commands = [s["run"] for s in test["steps"] if "run" in s]
    assert commands == ["uv sync --locked --extra dev", "uv run --no-sync --offline ruff check .",
                        "uv run --no-sync --offline python -m pytest"]
    image = flow["jobs"]["docker-image"]
    release = flow["jobs"]["create-release"]
    assert image["if"] == release["if"] == "github.ref_type == 'tag'"
    assert image["needs"] == "test"
    assert release["needs"] == ["test", "docker-image"]
    assert image["permissions"] == {"contents": "read", "packages": "write",
                                    "id-token": "write", "attestations": "write"}
    steps = image["steps"]
    validation = next(i for i, s in enumerate(steps) if "release_metadata.py" in s.get("run", ""))
    login = next(i for i, s in enumerate(steps) if s.get("uses", "").startswith("docker/login-action@"))
    preflight = next(i for i, s in enumerate(steps) if "registry_preflight.py" in s.get("run", ""))
    build = next(i for i, s in enumerate(steps) if s.get("uses", "").startswith("docker/build-push-action@"))
    assert validation < login < preflight < build
    assert steps[preflight]["env"]["GHCR_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
    options = steps[build]["with"]
    assert options["tags"] == "${{ env.IMAGE }}:${{ steps.meta.outputs.tag }}"
    assert options["platforms"] == "linux/amd64,linux/arm64"
    assert options["provenance"] == options["sbom"] == options["push"] == "true"
    assert any("setup-qemu" in s.get("uses", "") for s in steps)
    release_steps = release["steps"]
    assert not any("build-push" in s.get("uses", "") for s in release_steps)
    publish = release_steps[-1]["with"]
    assert publish["tag_name"] == "${{ steps.meta.outputs.tag }}"
    assert publish["prerelease"] == "${{ steps.meta.outputs.prerelease == 'true' }}"
    assert publish["body_path"] == "RELEASE_NOTES.md"
    assert "pypi" not in str(flow["jobs"]).lower().replace("not pypi", "")


def test_docker_locks_both_build_tools_and_runtime_dependencies():
    text = (ROOT / "Dockerfile").read_text()
    assert "ghcr.io/astral-sh/uv:0.11.30" in text
    assert "COPY pyproject.toml uv.lock README.md LICENSE" in text
    assert "uv sync --locked --only-group build --no-install-project" in text
    assert "uv build --no-build-isolation --offline --wheel --python /app/.venv/bin/python" in text
    assert "uv sync --locked --no-default-groups --no-dev --no-install-project" in text
    assert "uv pip install --python /app/.venv/bin/python --no-deps --offline /dist/*.whl" in text
    assert "pip install ." not in text
    assert "USER qatlas" in text
    assert "COPY --from=builder /app/.venv /app/.venv" in text
