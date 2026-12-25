"""Synchronize version copies from the AstrBot manifest.

``metadata.yaml`` is canonical because AstrBot Cloud requires a static version
before plugin import. The backend reads it at runtime. This command updates the
README version and the dashboard asset cache key, and checks the changelog's
latest release heading.

After changing ``metadata.yaml``, add a matching release entry to
``CHANGELOG.md`` and run ``python tools/sync_version.py``.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION_FIELD = re.compile(r"(?m)^version:\s*[\"']?v?(\d+\.\d+\.\d+)[\"']?\s*$")
README_VERSION = re.compile(r"(?m)^(当前发行版本为 \*\*)v\d+\.\d+\.\d+(\*\*，支持 AstrBot)")
SCRIPT_CACHE_KEY = re.compile(r'(?m)(<script src="\./app\.js\?v=)\d+\.\d+\.\d+(">)')
RELAY_SCRIPT_CACHE_KEY = re.compile(r'(?m)(<script src="\./relay\.js\?v=)\d+\.\d+\.\d+(">)')
CHANGELOG_HEADING = re.compile(r"(?m)^## v(\d+\.\d+\.\d+)(?:\s|$)")


def read_current_version() -> str:
    manifest = (ROOT / "metadata.yaml").read_text(encoding="utf-8-sig")
    match = VERSION_FIELD.search(manifest)
    if match is None:
        raise ValueError("metadata.yaml must contain one semantic version such as v1.2.3")
    return match.group(1)


def replace_once(contents: str, pattern: re.Pattern[str], replacement: str, label: str) -> str:
    updated, count = pattern.subn(replacement, contents, count=1)
    if count != 1:
        raise ValueError(f"Expected exactly one generated version marker in {label}, found {count}")
    return updated


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync release version mirrors from metadata.yaml")
    parser.add_argument("--check", action="store_true", help="report drift without writing files")
    args = parser.parse_args()

    version = read_current_version()
    readme_path = ROOT / "README.md"
    html_path = ROOT / "pages/console/index.html"
    app_path = ROOT / "pages/console/app.js"
    changelog_path = ROOT / "CHANGELOG.md"

    readme = readme_path.read_text(encoding="utf-8-sig")
    html = html_path.read_text(encoding="utf-8-sig")
    app = app_path.read_text(encoding="utf-8-sig")
    changelog = changelog_path.read_text(encoding="utf-8-sig")

    latest_entry = CHANGELOG_HEADING.search(changelog)
    if latest_entry is None or latest_entry.group(1) != version:
        latest = latest_entry.group(1) if latest_entry else "missing"
        raise ValueError(
            f"CHANGELOG.md starts with v{latest}, but metadata.yaml declares v{version}. "
            "Add the new release heading and notes before syncing."
        )
    if "var appScriptUrl = document.currentScript ? document.currentScript.src : \"\";" not in app:
        raise ValueError("pages/console/app.js must read its version from the script URL")

    expected_readme = replace_once(
        readme,
        README_VERSION,
        lambda match: f"{match.group(1)}v{version}{match.group(2)}",
        "README.md",
    )
    expected_html = replace_once(
        html,
        SCRIPT_CACHE_KEY,
        lambda match: f"{match.group(1)}{version}{match.group(2)}",
        "pages/console/index.html",
    )
    if RELAY_SCRIPT_CACHE_KEY.search(expected_html):
        expected_html = replace_once(
            expected_html,
            RELAY_SCRIPT_CACHE_KEY,
            lambda match: f"{match.group(1)}{version}{match.group(2)}",
            "pages/console/index.html",
        )
    changes = []
    if expected_readme != readme:
        changes.append(readme_path)
    if expected_html != html:
        changes.append(html_path)

    if args.check:
        if changes:
            for path in changes:
                print(f"version drift: {path.relative_to(ROOT)}")
            return 1
        print(f"version copies are synchronized at v{version}")
        return 0

    if readme != expected_readme:
        readme_path.write_text(expected_readme, encoding="utf-8")
    if html != expected_html:
        html_path.write_text(expected_html, encoding="utf-8")
    print(f"synchronized version copies at v{version}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as exc:
        print(f"version sync failed: {exc}", file=sys.stderr)
        raise SystemExit(2)
