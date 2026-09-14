"""Fail closed unless an authenticated GHCR probe proves a version tag absent.

This is a first-publication guard, not a recovery system. Existing images stop
publication: record their digest and recover only the missing Release. The CI
concurrency group serializes this workflow; external writers must also respect
tag immutability because the registry has no atomic compare-and-push operation.
"""

from __future__ import annotations

import argparse
import os
import re

import requests

ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


class PreflightError(RuntimeError):
    """Unknown state or existing artifact: publishing must stop."""


def _json(response):
    try:
        body = response.json()
    except ValueError:
        raise PreflightError("Registry returned invalid JSON; refusing to publish") from None
    if not isinstance(body, dict):
        raise PreflightError("Registry returned a non-object response")
    return body


def ensure_absent(session, repository: str, tag: str, username: str, password: str) -> None:
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", repository):
        raise PreflightError("Expected a lower-case owner/repository")
    if not re.fullmatch(r"v[A-Za-z0-9_.-]{1,127}", tag):
        raise PreflightError("Expected a version tag")
    if not username or not password:
        raise PreflightError("Explicit GHCR credentials are required")

    # Do not use anonymous fallback, Docker config, netrc, or redirects.
    response = session.get(
        "https://ghcr.io/token",
        params={"service": "ghcr.io", "scope": f"repository:{repository}:pull,push"},
        auth=(username, password), timeout=20, allow_redirects=False,
    )
    if response.status_code != 200:
        raise PreflightError(f"Authenticated token exchange failed (HTTP {response.status_code})")
    token = _json(response).get("token")
    if not isinstance(token, str) or not token:
        raise PreflightError("No authenticated registry token returned")
    headers = {"Authorization": f"Bearer {token}", "Accept": ACCEPT}
    response = session.get("https://ghcr.io/v2/", headers=headers, timeout=20, allow_redirects=False)
    if response.status_code != 200:
        raise PreflightError(f"Registry authentication check failed (HTTP {response.status_code})")
    response = session.get(
        f"https://ghcr.io/v2/{repository}/manifests/{tag}",
        headers=headers, timeout=20, allow_redirects=False,
    )
    if response.status_code == 200:
        digest = response.headers.get("Docker-Content-Digest", "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise PreflightError("Image already exists (digest unavailable); do not overwrite")
        raise PreflightError(
            f"Image already exists at ghcr.io/{repository}@{digest}; do not overwrite. "
            "Verify and reuse this digest; recover only the missing GitHub Release."
        )
    if response.status_code == 404:
        errors = _json(response).get("errors")
        if isinstance(errors, list) and errors and all(
            isinstance(error, dict) and error.get("code") in {"MANIFEST_UNKNOWN", "NAME_UNKNOWN"}
            for error in errors
        ):
            return
    raise PreflightError(f"Cannot confirm absence (HTTP {response.status_code}); refusing to publish")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", "").lower())
    parser.add_argument("--tag", default=os.environ.get("GITHUB_REF_NAME", ""))
    args = parser.parse_args()
    try:
        with requests.Session() as session:
            session.trust_env = False
            ensure_absent(session, args.repository, args.tag,
                          os.environ.get("GITHUB_ACTOR", ""), os.environ.get("GHCR_TOKEN", ""))
    except requests.RequestException:
        parser.exit(1, "Registry network/TLS failure; absence is unknown, refusing to publish\n")
    except PreflightError as exc:
        parser.exit(1, f"{exc}\n")
    print(f"Authenticated registry confirms {args.repository}:{args.tag} is absent")


if __name__ == "__main__":
    main()
