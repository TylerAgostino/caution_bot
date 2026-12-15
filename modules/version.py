"""Application version.

Git tags are the source of truth (tag.yml patches main, release.yml promotes a
tag and builds from it).  The frozen executable has no git checkout, so
release.yml writes modules/_build_version.py before packing and that baked
value wins here.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

UNKNOWN_VERSION = "unknown"
_REPO_ROOT = Path(__file__).resolve().parent.parent
# Same definition of a stable release tag as tag.yml and release.yml.
_STABLE_TAG = re.compile(r"v\d+\.\d+\.\d+$")


def _baked_version() -> str | None:
    """Version stamped into the build by release.yml, if this is one."""
    try:
        from modules import _build_version
    except ImportError:
        return None
    return getattr(_build_version, "BUILD_VERSION", None) or None


def _git_version() -> str | None:
    """Highest ``vX.Y.Z`` tag of the checkout, or None outside a git repo.

    ``git describe`` is deliberately not used: a promoted commit carries both
    the patch tag and the new minor tag (v1.3.2 and v1.4.0 both point at
    3ecaa19), and describe resolves the alphabetically first one.
    """
    try:
        result = subprocess.run(
            ["git", "tag", "-l", "v*", "--sort=-v:refname"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    for tag in result.stdout.split():
        if _STABLE_TAG.fullmatch(tag):
            return tag.removeprefix("v")
    return None


def get_version() -> str:
    """Human-readable version string, e.g. ``1.4.0``."""
    return _baked_version() or _git_version() or UNKNOWN_VERSION
