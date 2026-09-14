"""Validate inputs and Docker inspection data for read-only release verification."""

import argparse
import json
import os
from pathlib import Path
import re

from packaging.version import Version

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
INDEX_TYPES = {"application/vnd.oci.image.index.v1+json",
               "application/vnd.docker.distribution.manifest.list.v2+json"}
MANIFEST_TYPES = {"application/vnd.oci.image.manifest.v1+json",
                  "application/vnd.docker.distribution.manifest.v2+json"}
EXPECTED_PLATFORMS = {("linux", "amd64"), ("linux", "arm64")}


def validate_input(repository: str, tag: str) -> tuple[str, str]:
    repository = repository.lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", repository):
        raise ValueError("Expected the GitHub owner/repository")
    if not re.fullmatch(r"v[A-Za-z0-9_.-]{1,127}", tag):
        raise ValueError("Expected a safe v-prefixed container version tag")
    version = tag[1:]
    parsed = Version(version)
    if str(parsed) != version or parsed.epoch or parsed.local is not None:
        raise ValueError("Expected canonical PEP 440 without epoch/local")
    return f"ghcr.io/{repository}", version


def pinned_image(repo_digests, image: str) -> str:
    if not isinstance(repo_digests, list) or not all(isinstance(x, str) for x in repo_digests):
        raise ValueError("Expected Docker RepoDigests array")
    matches = {x for x in repo_digests if x.startswith(image + "@")}
    if len(matches) != 1:
        raise ValueError("Need exactly one digest belonging to the expected image")
    pinned = matches.pop()
    if not DIGEST.fullmatch(pinned.removeprefix(image + "@")):
        raise ValueError("Invalid image digest")
    return pinned


def verify_platforms(index) -> None:
    if (not isinstance(index, dict) or index.get("schemaVersion") != 2
            or not isinstance(index.get("mediaType"), str) or index["mediaType"] not in INDEX_TYPES):
        raise ValueError("Expected a multi-platform image index, not a child manifest")
    manifests = index.get("manifests")
    if not isinstance(manifests, list) or not manifests:
        raise ValueError("Missing index manifests")
    platforms, images, attestations = set(), set(), []
    for entry in manifests:
        if (not isinstance(entry, dict) or not isinstance(entry.get("mediaType"), str)
                or entry["mediaType"] not in MANIFEST_TYPES):
            raise ValueError("Invalid manifest descriptor")
        digest, platform = entry.get("digest", ""), entry.get("platform")
        annotations = entry.get("annotations", {})
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest) or not isinstance(platform, dict) or not isinstance(annotations, dict):
            raise ValueError("Invalid descriptor digest/platform/annotations")
        pair = (platform.get("os"), platform.get("architecture"))
        if not all(isinstance(part, str) for part in pair):
            raise ValueError("Invalid platform names")
        if pair == ("unknown", "unknown") and annotations.get("vnd.docker.reference.type") == "attestation-manifest":
            attestations.append(annotations.get("vnd.docker.reference.digest"))
        elif pair in EXPECTED_PLATFORMS and pair not in platforms:
            platforms.add(pair)
            images.add(digest)
        else:
            raise ValueError("Unexpected or duplicate platform descriptor")
    if platforms != EXPECTED_PLATFORMS:
        raise ValueError("Need exactly linux/amd64 and linux/arm64")
    if any(not isinstance(ref, str) or ref not in images for ref in attestations):
        raise ValueError("Attestation must reference an actual index image descriptor")


def emit_environment(**values):
    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as output:
        for key, value in values.items():
            print(f"{key}={value}", file=output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["input", "pin", "platforms"])
    parser.add_argument("path", type=Path, nargs="?")
    args = parser.parse_args()
    try:
        tag = os.environ["VERIFY_TAG"]
        image, version = validate_input(os.environ["GITHUB_REPOSITORY"], tag)
        if args.action == "input":
            emit_environment(IMAGE=image, RELEASE_TAG=tag, VERSION=version)
        else:
            if args.path is None:
                raise ValueError("Inspection JSON path is required")
            data = json.loads(args.path.read_text(encoding="utf-8"))
            if args.action == "pin":
                emit_environment(PINNED=pinned_image(data, image))
            else:
                verify_platforms(data)
                print("Index platforms verified: linux/amd64, linux/arm64")
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f"Release verification failed: {exc}\n")


if __name__ == "__main__":
    main()
