"""Offline input/inspection boundaries and the read-only workflow contract."""

import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

from scripts.verify_release import main, pinned_image, validate_input, verify_platforms

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "ghcr.io/owner/repo"
SHA = "sha256:" + "a" * 64


@pytest.mark.parametrize("tag", ["v0.8.2rc1", "v1.2.3", "v1.2.3.dev1", "v1.2.3.post1"])
def test_safe_pep440_tag_and_fixed_repository(tag):
    assert validate_input("Owner/Repo", tag) == (IMAGE, tag[1:])


@pytest.mark.parametrize("tag", [
    "latest", "1.2.3", "v01.2.3", "v1.2.3-rc1", "v1!1.2.3", "v1.2.3+local",
    "v1.2.3;id", "v1.2.3\nIMAGE=evil", "$(id)", "--privileged", "v" + "1" * 128,
])
def test_invalid_tag_rejected(tag):
    with pytest.raises(ValueError):
        validate_input("owner/repo", tag)


@pytest.mark.parametrize("repository", ["ghcr.io/owner/repo", "owner/repo/extra", "owner/repo\nx=y", "../repo"])
def test_cannot_supply_an_arbitrary_image(repository):
    with pytest.raises(ValueError):
        validate_input(repository, "v1.2.3")


def test_exact_repo_digest_selected_not_other_repository():
    assert pinned_image(["ghcr.io/other/repo@" + SHA, IMAGE + "@" + SHA], IMAGE) == IMAGE + "@" + SHA


@pytest.mark.parametrize("digests", [
    None, {}, [], [None], [IMAGE + ":v1.2.3"], [IMAGE + "@sha256:bad"],
    [IMAGE + "-other@" + SHA], ["ghcr.io/other/repo@" + SHA],
    [IMAGE + "@" + SHA, IMAGE + "@sha256:" + "b" * 64],
])
def test_missing_malformed_or_ambiguous_repo_digest_fails(digests):
    with pytest.raises(ValueError):
        pinned_image(digests, IMAGE)


def index_with_attestations():
    image_type = "application/vnd.oci.image.manifest.v1+json"
    return {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [
        {"mediaType": image_type, "digest": SHA, "platform": {"os": "linux", "architecture": "amd64"}},
        {"mediaType": image_type, "digest": "sha256:" + "b" * 64,
         "platform": {"os": "linux", "architecture": "arm64", "variant": "v8"}},
        {"mediaType": image_type, "digest": "sha256:" + "c" * 64,
         "platform": {"os": "unknown", "architecture": "unknown"},
         "annotations": {"vnd.docker.reference.type": "attestation-manifest", "vnd.docker.reference.digest": SHA}},
    ]}


def test_actual_platforms_ignore_only_identified_buildkit_attestations():
    verify_platforms(index_with_attestations())
    plain = index_with_attestations()
    plain["manifests"].pop()
    verify_platforms(plain)


@pytest.mark.parametrize("kind", ["child", "missing", "extra", "duplicate", "unlabelled_unknown", "bad_reference", "bad_platform", "bad_digest"])
def test_invalid_index_cannot_pass_platform_check(kind):
    data = copy.deepcopy(index_with_attestations())
    if kind == "child":
        data["mediaType"] = "application/vnd.oci.image.manifest.v1+json"
    elif kind == "missing":
        data["manifests"].pop(1)
    elif kind == "extra":
        data["manifests"][1]["platform"]["architecture"] = "s390x"
    elif kind == "duplicate":
        data["manifests"].append(data["manifests"][0])
    elif kind == "unlabelled_unknown":
        data["manifests"][2]["annotations"] = {}
    elif kind == "bad_reference":
        data["manifests"][2]["annotations"]["vnd.docker.reference.digest"] = "sha256:" + "d" * 64
    elif kind == "bad_platform":
        data["manifests"][0]["platform"]["os"] = []
    else:
        data["manifests"][0]["digest"] = "not-a-digest"
    with pytest.raises(ValueError):
        verify_platforms(data)


def test_cli_validates_before_emitting_environment(monkeypatch, tmp_path):
    output = tmp_path / "env"
    monkeypatch.setenv("GITHUB_ENV", str(output))
    monkeypatch.setenv("GITHUB_REPOSITORY", "Owner/Repo")
    monkeypatch.setenv("VERIFY_TAG", "v0.8.2rc1")
    monkeypatch.setattr("sys.argv", ["verify_release.py", "input"])
    main()
    assert output.read_text() == f"IMAGE={IMAGE}\nRELEASE_TAG=v0.8.2rc1\nVERSION=0.8.2rc1\n"
    data = tmp_path / "inspect.json"
    data.write_text(json.dumps([IMAGE + "@" + SHA]))
    monkeypatch.setattr("sys.argv", ["verify_release.py", "pin", str(data)])
    main()
    assert output.read_text().endswith(f"PINNED={IMAGE}@{SHA}\n")
    before = output.read_text()
    monkeypatch.setenv("VERIFY_TAG", "v1.2.3\nPINNED=evil")
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    assert output.read_text() == before


def test_workflow_is_manual_read_only_and_runs_pinned_isolated_smoke():
    text = (ROOT / ".github/workflows/verify-release.yml").read_text()
    flow = yaml.load(text, Loader=yaml.BaseLoader)
    assert list(flow["on"]) == ["workflow_dispatch"]
    assert flow["on"]["workflow_dispatch"]["inputs"] == {
        "tag": {"description": "Existing v-prefixed release tag to verify (not to publish)", "required": "true", "type": "string"}}
    assert flow["permissions"] == {"contents": "read", "packages": "read"}
    assert list(flow["jobs"]) == ["verify"]
    job = flow["jobs"]["verify"]
    assert "github.event.repository.default_branch" in job["if"]
    assert "permissions" not in job
    assert job["env"]["VERIFY_TAG"] == "${{ inputs.tag }}"
    steps = job["steps"]
    commands = [step.get("run", "") for step in steps]
    assert not any("${{ inputs." in command for command in commands)
    assert "uv sync --locked --extra dev" in commands
    actions = {step["uses"]: step.get("with", {}) for step in steps if "uses" in step}
    assert actions["actions/checkout@v4"]["persist-credentials"] == "false"
    assert actions["docker/login-action@v3"]["password"] == "${{ secrets.GITHUB_TOKEN }}"
    assert not any("build-push" in action or "gh-release" in action for action in actions)
    pull = next(i for i, cmd in enumerate(commands) if "docker pull" in cmd)
    platforms = next(i for i, cmd in enumerate(commands) if "imagetools inspect" in cmd)
    smoke = next(i for i, cmd in enumerate(commands) if "docker run" in cmd)
    assert next(i for i, cmd in enumerate(commands) if "verify_release.py input" in cmd) < pull < platforms < smoke
    assert '--platform linux/amd64 "$IMAGE:$RELEASE_TAG"' in commands[pull]
    assert '{{json .RepoDigests}}' in commands[pull]
    assert 'inspect --raw "$PINNED"' in commands[platforms]
    run = commands[smoke]
    for flag in ["--rm", "--pull=never", "--platform linux/amd64", "--network none", "--read-only",
                 "--cap-drop ALL", "--security-opt no-new-privileges", "--memory 1g", "--pids-limit 64"]:
        assert flag in run
    assert '--entrypoint python "$PINNED" -I -B -c' in run
    assert 'metadata.version("qatlas-search")' in run
    assert "qatlas_search.__version__ == actual == expected" in run
    assert '"site-packages" in origin.parts' in run
    for forbidden in ["--volume", "--mount", "--publish", "--privileged", "docker push", "docker build ", "git push", "gh release"]:
        assert forbidden not in "\n".join(commands)
    assert "GITHUB_STEP_SUMMARY" in commands[-1]
    assert '"$PINNED" "$VERSION"' in commands[-1]


def test_workflow_smoke_python_checks_site_packages_and_expected_version(monkeypatch):
    flow = yaml.load((ROOT / ".github/workflows/verify-release.yml").read_text(), Loader=yaml.BaseLoader)
    run = next(step["run"] for step in flow["jobs"]["verify"]["steps"] if "docker run" in step.get("run", ""))
    code = run.split("-c '\n", 1)[1].rsplit("\n'", 1)[0]
    module = Mock(__version__="0.8.2rc1", __file__="/app/.venv/lib/python3.12/site-packages/qatlas_search/__init__.py")
    monkeypatch.setitem(__import__("sys").modules, "qatlas_search", module)
    monkeypatch.setattr("sys.argv", ["-c", "0.8.2rc1"])
    monkeypatch.setattr("importlib.metadata.version", lambda name: "0.8.2rc1")
    exec(code, {})
    module.__file__ = "/app/src/qatlas_search/__init__.py"
    with pytest.raises(AssertionError):
        exec(code, {})
    module.__file__ = "/app/.venv/lib/python3.12/site-packages/qatlas_search/__init__.py"
    module.__version__ = "0.8.1"
    with pytest.raises(AssertionError):
        exec(code, {})
