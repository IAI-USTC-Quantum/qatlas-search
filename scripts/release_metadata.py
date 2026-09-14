"""Validate release metadata before any artifact push; no network or Git writes."""

from __future__ import annotations

import argparse
from datetime import date
import os
from pathlib import Path
import re
import tomllib

from packaging.version import Version


def validate_release(root: Path, tag: str) -> tuple[dict[str, str], str]:
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = project["project"]["version"]
    parsed = Version(version)
    if str(parsed) != version or parsed.epoch or parsed.local is not None:
        raise ValueError("Use canonical PEP 440 without epoch/local")
    if tag != f"v{version}":
        raise ValueError("tag != package version")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
        raise ValueError("Version is not a valid container tag (maximum 128 characters)")
    if (root / "VERSION").read_text(encoding="utf-8").strip() != version:
        raise ValueError("VERSION drift")
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    entries = [p for p in lock["package"] if p["name"] == project["project"]["name"]]
    if len(entries) != 1 or entries[0]["version"] != version:
        raise ValueError("uv.lock project version drift")

    text = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    pattern = rf"^## v{re.escape(version)} \((\d{{4}}-\d{{2}}-\d{{2}})\)[ \t]*$"
    heads = list(re.finditer(pattern, text, re.MULTILINE))
    if len(heads) != 1:
        raise ValueError("Need exactly one full changelog heading: ## vVERSION (YYYY-MM-DD)")
    date.fromisoformat(heads[0].group(1))
    notes = re.split(r"^##[ \t]+", text[heads[0].end():], maxsplit=1, flags=re.MULTILINE)[0].strip()
    if not notes:
        raise ValueError("Empty release notes")
    return {"version": version, "tag": tag, "prerelease": str(parsed.is_prerelease).lower()}, notes


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--tag", default=os.environ.get("GITHUB_REF_NAME"), required=False)
    parser.add_argument("--notes", type=Path, required=True)
    parser.add_argument("--github-output", type=Path, default=os.environ.get("GITHUB_OUTPUT"))
    args = parser.parse_args()
    try:
        metadata, notes = validate_release(args.root, args.tag)
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(1, f"Release validation failed: {exc}\n")
    args.notes.write_text(notes + "\n", encoding="utf-8")
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as output:
            for key, value in metadata.items():
                print(f"{key}={value}", file=output)
    print(f"Validated {metadata['tag']} (prerelease={metadata['prerelease']})")


if __name__ == "__main__":
    main()
