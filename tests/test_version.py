"""modules.version — where the reported version comes from."""

from __future__ import annotations

import subprocess
import sys
import types

from modules import version as version_module


def test_baked_version_wins_over_git_tag(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "modules._build_version",
        types.SimpleNamespace(BUILD_VERSION="2.3.4"),
    )
    monkeypatch.setattr(version_module, "_git_version", lambda: "9.9.9")
    assert version_module.get_version() == "2.3.4"


def test_falls_back_to_git_tag(monkeypatch):
    monkeypatch.delitem(sys.modules, "modules._build_version", raising=False)
    monkeypatch.setattr(version_module, "_git_version", lambda: "1.4.0")
    assert version_module.get_version() == "1.4.0"


def test_unknown_when_nothing_stamped_or_tagged(monkeypatch):
    monkeypatch.delitem(sys.modules, "modules._build_version", raising=False)
    monkeypatch.setattr(version_module, "_git_version", lambda: None)
    assert version_module.get_version() == version_module.UNKNOWN_VERSION


def test_empty_baked_value_is_ignored(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "modules._build_version",
        types.SimpleNamespace(BUILD_VERSION=""),
    )
    monkeypatch.setattr(version_module, "_git_version", lambda: "1.4.0")
    assert version_module.get_version() == "1.4.0"


def test_highest_stable_tag_wins(monkeypatch):
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append((cmd, kwargs.get("cwd")))
        # 3ecaa19 carries both tags: the promotion must not report the patch.
        return subprocess.CompletedProcess(
            cmd, 0, stdout="v1.4.0\nv1.3.2\nv1.3.1\nv1.4.0-rc1\n", stderr=""
        )

    monkeypatch.setattr(version_module.subprocess, "run", fake_run)
    assert version_module._git_version() == "1.4.0"
    assert seen == [
        (["git", "tag", "-l", "v*", "--sort=-v:refname"], version_module._REPO_ROOT)
    ]


def test_git_version_none_when_no_stable_tag(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="v1.4.0-rc1\n", stderr="")

    monkeypatch.setattr(version_module.subprocess, "run", fake_run)
    assert version_module._git_version() is None


def test_git_version_none_when_git_fails(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 128, stdout="", stderr="fatal: not a git repository"
        )

    monkeypatch.setattr(version_module.subprocess, "run", fake_run)
    assert version_module._git_version() is None


def test_git_version_none_when_git_missing(monkeypatch):
    def boom(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(version_module.subprocess, "run", boom)
    assert version_module._git_version() is None
